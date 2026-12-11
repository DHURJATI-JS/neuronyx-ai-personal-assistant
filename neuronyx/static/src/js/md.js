// Safe Markdown -> DOM renderer (no innerHTML, no regex). Handles streaming (unclosed fences).
import { copyText, h, toast } from "./core.js";

const SAFE_SCHEMES = ["http://", "https://", "mailto:"];

function safeHref(url) {
  const value = url.trim();
  if (value.startsWith("/") && !value.startsWith("//")) return value;
  const lower = value.toLowerCase();
  return SAFE_SCHEMES.some((scheme) => lower.startsWith(scheme)) ? value : null;
}

function isDigits(text) {
  if (!text) return false;
  for (const ch of text) if (ch < "0" || ch > "9") return false;
  return true;
}

function isWordChar(ch) {
  return !!ch && (ch.toLowerCase() !== ch.toUpperCase() || (ch >= "0" && ch <= "9"));
}

// ------------------------------------------------------------------ inline
export function inline(text) {
  const out = [];
  let buf = "";
  const flush = () => {
    if (buf) out.push(document.createTextNode(buf));
    buf = "";
  };
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    const next = text[i + 1];
    if (ch === "\\" && next && "\\`*_[]()#+-.!~|>".includes(next)) {
      buf += next;
      i += 2;
      continue;
    }
    if (ch === "`") {
      const end = text.indexOf("`", i + 1);
      if (end > i) {
        flush();
        out.push(h("code", {}, text.slice(i + 1, end)));
        i = end + 1;
        continue;
      }
    }
    if ((ch === "*" && next === "*") || (ch === "_" && next === "_" && !isWordChar(text[i - 1]))) {
      const marker = ch + ch;
      const end = text.indexOf(marker, i + 2);
      if (end > i + 2) {
        flush();
        out.push(h("strong", {}, inline(text.slice(i + 2, end))));
        i = end + 2;
        continue;
      }
    }
    if (ch === "~" && next === "~") {
      const end = text.indexOf("~~", i + 2);
      if (end > i + 2) {
        flush();
        out.push(h("del", {}, inline(text.slice(i + 2, end))));
        i = end + 2;
        continue;
      }
    }
    if ((ch === "*" || (ch === "_" && !isWordChar(text[i - 1]))) && next && next !== " " && next !== ch) {
      const end = text.indexOf(ch, i + 1);
      if (end > i + 1 && text[end - 1] !== " " && (ch === "*" || !isWordChar(text[end + 1]))) {
        flush();
        out.push(h("em", {}, inline(text.slice(i + 1, end))));
        i = end + 1;
        continue;
      }
    }
    if (ch === "[") {
      const close = text.indexOf("]", i + 1);
      if (close > i && text[close + 1] === "(") {
        const end = text.indexOf(")", close + 2);
        if (end > close) {
          const href = safeHref(text.slice(close + 2, end));
          flush();
          const label = inline(text.slice(i + 1, close));
          out.push(href ? h("a", { href, target: href.startsWith("/") ? null : "_blank", rel: "noopener noreferrer nofollow" }, label) : h("span", {}, label));
          i = end + 1;
          continue;
        }
      }
    }
    if ((ch === "h" && (text.startsWith("https://", i) || text.startsWith("http://", i))) && !isWordChar(text[i - 1])) {
      let end = i;
      while (end < text.length && !" \n\t<>\"'".includes(text[end])) end += 1;
      while (end > i && ".,;:!?)".includes(text[end - 1])) end -= 1;
      const url = text.slice(i, end);
      flush();
      out.push(h("a", { href: url, target: "_blank", rel: "noopener noreferrer nofollow" }, url));
      i = end;
      continue;
    }
    buf += ch;
    i += 1;
  }
  flush();
  return out;
}

// -------------------------------------------------------------- highlight
const KEYWORDS = new Set((
  "abstract and as assert async await break case catch class const continue def del default do elif else enum " +
  "except export extends false final finally fn for from func function global go if impl import in instanceof " +
  "interface is lambda let loop match mod mut new nil none not null of or package pass private protected pub " +
  "public raise return self static struct super switch this throw throws true try type typeof use var void " +
  "while with yield select insert update delete into values where join left right inner outer on group by order " +
  "limit create table drop alter primary key foreign references begin end then fi done esac echo local"
).split(" "));
const HASH_COMMENT = new Set(["python", "py", "bash", "sh", "shell", "zsh", "yaml", "yml", "ruby", "rb", "toml", "powershell", "ps1", "dockerfile", "r", "perl"]);

export function highlight(code, lang = "") {
  const frag = document.createDocumentFragment();
  const language = lang.toLowerCase();
  const hashComments = HASH_COMMENT.has(language);
  const sqlComments = language === "sql";
  let i = 0;
  let plain = "";
  const push = (cls, text) => {
    if (plain) {
      frag.append(document.createTextNode(plain));
      plain = "";
    }
    frag.append(h("span", { class: cls }, text));
  };
  while (i < code.length) {
    const ch = code[i];
    const next = code[i + 1];
    if ((ch === "/" && next === "/" && !hashComments) || (ch === "#" && hashComments) || (sqlComments && ch === "-" && next === "-")) {
      let end = code.indexOf("\n", i);
      if (end < 0) end = code.length;
      push("tok-c", code.slice(i, end));
      i = end;
      continue;
    }
    if (ch === "/" && next === "*") {
      let end = code.indexOf("*/", i + 2);
      end = end < 0 ? code.length : end + 2;
      push("tok-c", code.slice(i, end));
      i = end;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === "`") {
      let end = i + 1;
      while (end < code.length && code[end] !== ch) {
        if (code[end] === "\\") end += 1;
        if (code[end] === "\n" && ch !== "`") break;
        end += 1;
      }
      push("tok-s", code.slice(i, Math.min(end + 1, code.length)));
      i = end + 1;
      continue;
    }
    if (ch >= "0" && ch <= "9" && !isWordChar(code[i - 1])) {
      let end = i;
      while (end < code.length && (isWordChar(code[end]) || code[end] === ".")) end += 1;
      push("tok-n", code.slice(i, end));
      i = end;
      continue;
    }
    if (isWordChar(ch) || ch === "_" || ch === "$") {
      let end = i;
      while (end < code.length && (isWordChar(code[end]) || code[end] === "_" || code[end] === "$")) end += 1;
      const word = code.slice(i, end);
      if (KEYWORDS.has(word) || KEYWORDS.has(word.toLowerCase()) && sqlComments) push("tok-k", word);
      else if (code[end] === "(") push("tok-f", word);
      else plain += word;
      i = end;
      continue;
    }
    plain += ch;
    i += 1;
  }
  if (plain) frag.append(document.createTextNode(plain));
  return frag;
}

function codeBlock(code, lang) {
  const codeEl = h("code", {}, highlight(code, lang));
  const copy = h("button", {
    class: "nyx-btn nyx-btn-ghost nyx-btn-sm !py-0",
    type: "button",
    onclick: () => copyText(code).then(() => toast("copied to clipboard", "ok", 1500)),
  }, "copy");
  return h("pre", {}, h("div", { class: "nyx-code-head" }, h("span", {}, lang || "text"), copy), codeEl);
}

// ------------------------------------------------------------------- blocks
function listMarker(line) {
  const trimmed = line.trimStart();
  const indent = line.length - trimmed.length;
  if (trimmed.startsWith("- ") || trimmed.startsWith("* ") || trimmed.startsWith("+ ")) {
    return { ordered: false, indent, text: trimmed.slice(2) };
  }
  const dot = trimmed.indexOf(". ");
  const paren = trimmed.indexOf(") ");
  const cut = dot > 0 && (paren < 0 || dot < paren) ? dot : paren;
  if (cut > 0 && cut <= 3 && isDigits(trimmed.slice(0, cut))) {
    return { ordered: true, indent, text: trimmed.slice(cut + 2), start: Number(trimmed.slice(0, cut)) };
  }
  return null;
}

function tableCells(line) {
  let row = line.trim();
  if (row.startsWith("|")) row = row.slice(1);
  if (row.endsWith("|")) row = row.slice(0, -1);
  return row.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line) {
  const cells = tableCells(line);
  return cells.length > 0 && cells.every((cell) => cell.length > 0 && [...cell].every((c) => c === "-" || c === ":" || c === " "));
}

export function renderMarkdown(source) {
  const frag = document.createDocumentFragment();
  const lines = String(source || "").split("\n");
  let i = 0;
  let para = [];
  const flushPara = () => {
    if (!para.length) return;
    const p = h("p");
    para.forEach((line, index) => {
      if (index) p.append(h("br"));
      p.append(...inline(line));
    });
    frag.append(p);
    para = [];
  };
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (trimmed.startsWith("```")) {
      flushPara();
      const lang = trimmed.slice(3).trim().split(" ")[0];
      const body = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        body.push(lines[i]);
        i += 1;
      }
      i += 1;
      frag.append(codeBlock(body.join("\n"), lang));
      continue;
    }
    if (!trimmed) {
      flushPara();
      i += 1;
      continue;
    }
    if (trimmed.startsWith("#")) {
      let level = 0;
      while (trimmed[level] === "#") level += 1;
      if (level <= 6 && trimmed[level] === " ") {
        flushPara();
        frag.append(h(`h${Math.min(level, 4)}`, {}, inline(trimmed.slice(level + 1))));
        i += 1;
        continue;
      }
    }
    if ((trimmed.startsWith("---") || trimmed.startsWith("***") || trimmed.startsWith("___")) && [...trimmed].every((c) => c === trimmed[0])) {
      flushPara();
      frag.append(h("hr"));
      i += 1;
      continue;
    }
    if (trimmed.startsWith(">")) {
      flushPara();
      const quote = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        quote.push(lines[i].trim().slice(1).trimStart());
        i += 1;
      }
      frag.append(h("blockquote", {}, renderMarkdown(quote.join("\n"))));
      continue;
    }
    if (trimmed.startsWith("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      flushPara();
      const head = tableCells(line);
      const table = h("table", {}, h("thead", {}, h("tr", {}, head.map((cell) => h("th", {}, inline(cell))))));
      const body = h("tbody");
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        body.append(h("tr", {}, tableCells(lines[i]).map((cell) => h("td", {}, inline(cell)))));
        i += 1;
      }
      table.append(body);
      frag.append(table);
      continue;
    }
    const marker = listMarker(line);
    if (marker) {
      flushPara();
      const root = h(marker.ordered ? "ol" : "ul");
      if (marker.ordered && marker.start > 1) root.setAttribute("start", String(marker.start));
      let lastItem = null;
      let nested = null;
      while (i < lines.length) {
        const item = listMarker(lines[i]);
        if (!item) {
          if (lines[i].trim() && lastItem && lines[i].startsWith("  ")) {
            lastItem.append(h("br"), ...inline(lines[i].trim()));
            i += 1;
            continue;
          }
          break;
        }
        if (item.indent >= marker.indent + 2 && lastItem) {
          if (!nested) {
            nested = h(item.ordered ? "ol" : "ul");
            lastItem.append(nested);
          }
          nested.append(h("li", {}, inline(item.text)));
        } else {
          nested = null;
          lastItem = h("li", {}, inline(item.text));
          root.append(lastItem);
        }
        i += 1;
      }
      frag.append(root);
      continue;
    }
    para.push(line);
    i += 1;
  }
  flushPara();
  return frag;
}

export function renderInto(el, source) {
  while (el.firstChild) el.removeChild(el.firstChild);
  el.append(renderMarkdown(source));
}
