"""Long-term memory: life-event facts, smart suggestions and cross-chat recall.

* ``detect_topics`` spots life events ("I'm sick", "flying to Rome friday",
  "interview tomorrow") with a phrase lexicon over word tokens, skipping negated
  mentions ("I'm not sick anymore").
* Facts are stored with an expiry; ``suggestions`` turns active facts into the
  context-aware placeholders shown in the e-mail composer, chat box and office
  apps, e.g. "You said you were sick earlier - would you like to use this topic
  and write a sick-leave email?".
* ``recall``/``hybrid_search`` query every conversation (chat, live voice,
  terminal, API) through EmbeddingGemma vectors in pgvector, fused with
  PostgreSQL full-text ranking (Reciprocal Rank Fusion), so search still works
  when the embedding server is down.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Float, and_, cast, func, literal, select, update

from ..core.jobs import JobContext, handler
from ..core.text import phrase_tuple, split_sentences, truncate_chars, words
from ..db import session_scope
from ..llm.base import ChatMessage
from ..llm.embeddings import EmbeddingUnavailable
from ..models import Conversation, MemoryFact, Message
from ..state import state

log = logging.getLogger("neuronyx.memory")

NEGATORS = frozenset({"not", "no", "never", "isn't", "wasn't", "aren't", "don't", "didn't", "nobody", "without", "neither", "nor"})
NEGATED_AFTER = (phrase_tuple("anymore"), phrase_tuple("any more"), phrase_tuple("no longer"))
FIRST_PERSON = frozenset({"i", "i'm", "im", "i've", "ive", "i'd", "i'll", "me", "my", "myself", "we", "we're", "our", "us"})
THIRD_PARTY = frozenset({"friend", "friends", "mom", "mum", "mother", "dad", "father", "brother", "sister", "wife", "husband",
                         "son", "daughter", "boss", "colleague", "coworker", "he", "she", "they", "him", "her", "them",
                         "grandma", "grandpa", "kid", "kids", "baby", "cousin", "uncle", "aunt", "partner", "girlfriend",
                         "boyfriend", "dog", "cat", "neighbour", "neighbor", "roommate", "teacher", "manager"})


@dataclass(frozen=True, slots=True)
class Topic:
    key: str
    kind: str
    phrases: tuple[tuple[str, ...], ...]
    said: str  # "you were sick"
    ttl_days: int
    actions: dict[str, str]  # context -> "write a sick-leave email to your manager"
    prompts: dict[str, str] = field(default_factory=dict)  # context -> prompt text handed to the AI
    first_person: bool = True


def _t(*phrases: str) -> tuple[tuple[str, ...], ...]:
    return tuple(phrase_tuple(p) for p in phrases)


TOPICS: tuple[Topic, ...] = (
    Topic("sick", "health", _t("sick", "ill", "unwell", "fever", "flu", "a cold", "headache", "migraine", "covid", "cough",
          "sore throat", "stomach ache", "stomachache", "not feeling well", "feeling unwell", "under the weather",
          "food poisoning", "vomiting", "throwing up", "the doctor", "a doctor", "hospital"),
          "you were sick", 7,
          {"email": "write a sick-leave email", "chat": "get some gentle recovery tips", "doc": "draft a medical leave application"},
          {"email": "Write a short, polite sick-leave email to my manager. I'm unwell ({fact}).",
           "chat": "I'm not feeling well ({fact}). Give me a few gentle, practical recovery tips.",
           "doc": "Draft a formal medical leave application letter. Context: {fact}"}),
    Topic("travel", "travel", _t("trip", "travel", "traveling", "travelling", "vacation", "holiday", "holidays", "flight",
          "flying to", "fly to", "visiting", "road trip", "tour", "backpacking"),
          "you're planning a trip", 30,
          {"email": "write an out-of-office reply", "chat": "plan your itinerary", "doc": "build a packing checklist"},
          {"email": "Write an out-of-office auto-reply for my trip. Context: {fact}",
           "chat": "Help me plan an itinerary for my trip. Context: {fact}",
           "doc": "Create a packing checklist document for my trip. Context: {fact}"}),
    Topic("interview", "work", _t("interview", "job interview", "interviewing"),
          "you have an interview", 14,
          {"email": "write a thank-you note after the interview", "chat": "practice likely interview questions", "doc": "prepare interview notes"},
          {"email": "Write a thank-you email after my job interview. Context: {fact}",
           "chat": "Run a mock interview with me. Context: {fact}",
           "doc": "Prepare structured interview notes and answers. Context: {fact}"}),
    Topic("deadline", "work", _t("deadline", "due tomorrow", "due today", "due date", "submission", "due on", "due by"),
          "you have a deadline coming up", 7,
          {"email": "ask for a deadline extension", "chat": "break the work into a plan", "doc": "create a project checklist"},
          {"email": "Write a polite email asking for a short deadline extension. Context: {fact}",
           "chat": "Break my work into a realistic plan before the deadline. Context: {fact}",
           "doc": "Create a project checklist document. Context: {fact}"}),
    Topic("meeting", "work", _t("meeting", "standup", "stand-up", "call with", "presentation", "client call"),
          "you have a meeting", 3,
          {"email": "send a meeting follow-up", "chat": "prepare your talking points", "doc": "draft the meeting agenda"},
          {"email": "Write a concise meeting follow-up email with action items. Context: {fact}",
           "chat": "Help me prepare talking points for my meeting. Context: {fact}",
           "doc": "Draft a meeting agenda document. Context: {fact}"}),
    Topic("birthday", "event", _t("birthday", "bday", "b-day"),
          "there's a birthday coming up", 14,
          {"email": "write a birthday wish", "chat": "find thoughtful gift ideas", "doc": "plan the celebration"},
          {"email": "Write a warm birthday wish email. Context: {fact}",
           "chat": "Suggest thoughtful birthday gift ideas. Context: {fact}",
           "doc": "Create a birthday party plan document. Context: {fact}"}),
    Topic("stressed", "mood", _t("stressed", "stress", "anxious", "anxiety", "overwhelmed", "burned out", "burnt out",
          "burnout", "exhausted", "can't sleep", "cant sleep", "insomnia", "panicking"),
          "you've been feeling stressed", 5,
          {"email": "request a day off", "chat": "try a two-minute breathing exercise", "doc": "write a calmer weekly plan"},
          {"email": "Write a short email requesting a personal day off. Context: {fact}",
           "chat": "Guide me through a two-minute breathing exercise. Context: {fact}",
           "doc": "Write a calmer, realistic weekly plan document. Context: {fact}"}),
    Topic("sad", "mood", _t("sad", "lonely", "depressed", "heartbroken", "feeling down", "feel down", "upset", "miserable"),
          "you were feeling down", 3,
          {"email": "reach out to a friend", "chat": "talk it through", "doc": "start a gratitude journal"},
          {"email": "Write a casual message to reach out to a close friend. Context: {fact}",
           "chat": "I've been feeling down. Can we talk it through? Context: {fact}",
           "doc": "Start a gentle gratitude journal page for me. Context: {fact}"}),
    Topic("exam", "education", _t("exam", "exams", "finals", "midterm", "midterms", "quiz", "test tomorrow", "studying for"),
          "you have exams coming up", 14,
          {"email": "write to your teacher", "chat": "make a study plan", "doc": "create revision notes"},
          {"email": "Write a polite email to my teacher about my exam. Context: {fact}",
           "chat": "Make me a focused study plan. Context: {fact}",
           "doc": "Create revision notes document. Context: {fact}"}),
    Topic("moving", "life", _t("moving house", "moving out", "moving to", "relocating", "new apartment", "new house", "new flat"),
          "you're moving", 30,
          {"email": "tell people your new address", "chat": "plan the move", "doc": "build a moving checklist"},
          {"email": "Write an email telling friends my new address. Context: {fact}",
           "chat": "Help me plan my move step by step. Context: {fact}",
           "doc": "Create a moving checklist document. Context: {fact}"}),
    Topic("new_job", "work", _t("new job", "got the job", "job offer", "offer letter", "promotion", "got promoted"),
          "you had news about a job", 30,
          {"email": "write an offer acceptance email", "chat": "plan your first week", "doc": "draft a 30-60-90 day plan"},
          {"email": "Write a professional job offer acceptance email. Context: {fact}",
           "chat": "Help me plan my first week at the new job. Context: {fact}",
           "doc": "Draft a 30-60-90 day plan document. Context: {fact}"}),
    Topic("resign", "work", _t("resign", "resigning", "resignation", "quit my job", "quitting my job", "notice period"),
          "you're thinking about resigning", 30,
          {"email": "write a resignation email", "chat": "weigh the decision", "doc": "draft a resignation letter"},
          {"email": "Write a respectful resignation email. Context: {fact}",
           "chat": "Help me weigh the pros and cons of resigning. Context: {fact}",
           "doc": "Draft a formal resignation letter. Context: {fact}"}),
    Topic("payment", "finance", _t("invoice", "unpaid", "overdue", "refund", "rent is due", "bills", "pay the bill"),
          "you mentioned a payment", 14,
          {"email": "send a payment reminder", "chat": "plan your budget", "doc": "create a budget sheet"},
          {"email": "Write a polite payment reminder email. Context: {fact}",
           "chat": "Help me plan my monthly budget. Context: {fact}",
           "doc": "Create a simple budget document. Context: {fact}"}),
    Topic("celebration", "event", _t("wedding", "anniversary", "engaged", "engagement", "graduation", "graduated", "baby shower"),
          "there's a celebration coming up", 30,
          {"email": "write a congratulations note", "chat": "find gift ideas", "doc": "plan the event"},
          {"email": "Write a heartfelt congratulations email. Context: {fact}",
           "chat": "Suggest gift ideas for the celebration. Context: {fact}",
           "doc": "Create an event plan document. Context: {fact}"}),
    Topic("late", "work", _t("running late", "overslept", "missed the bus", "missed my train", "stuck in traffic"),
          "you were running late", 1,
          {"email": "send a quick apology for the delay", "chat": "rearrange today's plan", "doc": "note the delay"},
          {"email": "Write a short apology email for running late. Context: {fact}",
           "chat": "Help me rearrange today's schedule. Context: {fact}",
           "doc": "Write a brief note about today's delay. Context: {fact}"}),
)
TOPIC_BY_KEY = {topic.key: topic for topic in TOPICS}
TOPIC_PRIORITY = {
    "sick": 0, "late": 0, "stressed": 1, "sad": 1, "deadline": 1, "interview": 1, "meeting": 2, "exam": 2,
    "payment": 2, "resign": 3, "new_job": 3, "moving": 3, "travel": 3, "birthday": 3, "celebration": 3,
}

EVERGREEN = {
    "email": [
        ("Draft a polite follow-up email", "Write a polite follow-up email to someone who hasn't replied yet."),
        ("Write a thank-you note", "Write a short, warm thank-you email."),
        ("Request a meeting", "Write an email requesting a 30-minute meeting next week."),
    ],
    "chat": [
        ("Plan my day", "Help me plan my day in time blocks."),
        ("Play something calm", "Play some calm music."),
        ("Plan a weekend trip", "Plan a relaxing weekend trip for me."),
        ("Brainstorm business ideas", "Brainstorm three small business ideas I could start with little money."),
    ],
    "doc": [
        ("Create a project proposal", "Create a one-page project proposal document."),
        ("Write meeting notes template", "Create a reusable meeting notes template document."),
    ],
}


@dataclass(slots=True)
class DetectedTopic:
    topic: Topic
    sentence: str


def _negated(tokens: list[str], index: int, size: int) -> bool:
    window = tokens[max(0, index - 3) : index]
    if any(tok in NEGATORS for tok in window):
        return True
    after = tokens[index + size : index + size + 3]
    return any(tuple(after[: len(p)]) == p for p in NEGATED_AFTER)


def detect_topics(text: str) -> list[DetectedTopic]:
    found: dict[str, DetectedTopic] = {}
    for sentence in split_sentences(text, min_chars=1):
        tokens = words(sentence)
        if not tokens:
            continue
        has_first_person = any(tok in FIRST_PERSON for tok in tokens)
        for topic in TOPICS:
            if topic.key in found:
                continue
            for phrase in topic.phrases:
                size = len(phrase)
                for index in range(len(tokens) - size + 1):
                    if tuple(tokens[index : index + size]) != phrase:
                        continue
                    if _negated(tokens, index, size):
                        continue
                    if topic.first_person and not has_first_person:
                        continue
                    if topic.first_person and any(tok in THIRD_PARTY for tok in tokens[max(0, index - 4) : index]):
                        continue  # "my mom is sick" is not about the user
                    found[topic.key] = DetectedTopic(topic, truncate_chars(sentence.strip(), 300))
                    break
                if topic.key in found:
                    break
    return list(found.values())


async def record_facts(text: str, source_message_id: int | None) -> list[str]:
    detected = detect_topics(text)
    if not detected:
        return []
    now = datetime.now(UTC)
    keys: list[str] = []
    async with session_scope() as db:
        existing = {
            row[0]: row[1]
            for row in (
                await db.execute(
                    select(MemoryFact.topic, MemoryFact.id).where(
                        MemoryFact.topic.in_([d.topic.key for d in detected]),
                        MemoryFact.dismissed.is_(False),
                        (MemoryFact.expires_at.is_(None)) | (MemoryFact.expires_at > now),
                    )
                )
            ).all()
        }
        for item in detected:
            expires = now + timedelta(days=item.topic.ttl_days)
            if item.topic.key in existing:
                await db.execute(
                    update(MemoryFact)
                    .where(MemoryFact.id == existing[item.topic.key])
                    .values(text=item.sentence, created_at=now, expires_at=expires, source_message_id=source_message_id, embedding=None)
                )
            else:
                db.add(MemoryFact(kind=item.topic.kind, topic=item.topic.key, text=item.sentence,
                                  source_message_id=source_message_id, expires_at=expires, confidence=0.75))
            keys.append(item.topic.key)
    return keys


def _ago(moment: datetime) -> str:
    delta = datetime.now(UTC) - moment
    if delta < timedelta(hours=1):
        return "earlier today"
    if delta < timedelta(days=1):
        return f"{int(delta.total_seconds() // 3600)}h ago"
    days = delta.days
    return "yesterday" if days == 1 else f"{days} days ago"


async def active_facts(limit: int = 8) -> list[MemoryFact]:
    now = datetime.now(UTC)
    async with session_scope() as db:
        rows = (
            await db.execute(
                select(MemoryFact)
                .where(MemoryFact.dismissed.is_(False), (MemoryFact.expires_at.is_(None)) | (MemoryFact.expires_at > now))
                .order_by(MemoryFact.created_at.desc())
                .limit(limit * 3)
            )
        ).scalars().all()
    unique: dict[str, MemoryFact] = {}
    for fact in rows:
        unique.setdefault(fact.topic, fact)
    # time-sensitive life events (being sick, running late, a deadline) lead; then the most recent
    ordered = sorted(unique.values(), key=lambda f: (TOPIC_PRIORITY.get(f.topic, 5), -f.created_at.timestamp()))
    return ordered[:limit]


async def suggestions(context: str = "chat", limit: int = 5) -> list[dict[str, Any]]:
    context = context if context in ("email", "chat", "doc") else "chat"
    items: list[dict[str, Any]] = []
    for fact in await active_facts(limit):
        topic = TOPIC_BY_KEY.get(fact.topic)
        if topic is None:
            continue
        action = topic.actions.get(context, topic.actions["chat"])
        prompt = topic.prompts.get(context, "{fact}").replace("{fact}", fact.text)
        items.append({
            "fact_id": fact.id,
            "topic": fact.topic,
            "kind": fact.kind,
            "when": _ago(fact.created_at),
            "text": f"You said {topic.said} {_ago(fact.created_at)} — would you like to use this topic and {action}?",
            "placeholder": f"You said {topic.said} earlier — would you like to use this topic and {action}?",
            "prompt": prompt,
            "source": "memory",
        })
    for label, prompt in EVERGREEN[context]:
        if len(items) >= limit:
            break
        items.append({"fact_id": None, "topic": None, "kind": "tip", "when": "", "text": label,
                      "placeholder": label + "…", "prompt": prompt, "source": "evergreen"})
    return items[:limit]


async def dismiss_fact(fact_id: int) -> bool:
    async with session_scope() as db:
        result = await db.execute(update(MemoryFact).where(MemoryFact.id == fact_id).values(dismissed=True).returning(MemoryFact.id))
        return result.scalar_one_or_none() is not None


def facts_prompt(facts: list[MemoryFact]) -> str:
    if not facts:
        return ""
    lines = []
    for fact in facts:
        topic = TOPIC_BY_KEY.get(fact.topic)
        label = topic.said if topic else fact.topic
        lines.append(f"- ({fact.kind}) {label}, {_ago(fact.created_at)}: \"{truncate_chars(fact.text, 160)}\"")
    return "Recent things the user told you (mention them only when relevant, kindly):\n" + "\n".join(lines)


# ------------------------------------------------------------------ recall
@dataclass(slots=True)
class Hit:
    message_id: int
    conversation_id: int
    conversation_title: str
    mode: str
    role: str
    content: str
    created_at: datetime
    score: float
    vector_score: float | None = None
    text_rank: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id,
            "conversation_id": self.conversation_id,
            "conversation_title": self.conversation_title,
            "mode": self.mode,
            "role": self.role,
            "content": self.content,
            "created_at": self.created_at.isoformat(),
            "score": round(self.score, 4),
            "similarity": round(self.vector_score, 4) if self.vector_score is not None else None,
        }


async def _vector_ids(query_vec: list[float], limit: int, exclude_conversation: int | None, roles: tuple[str, ...]) -> list[tuple[int, float]]:
    distance = Message.embedding.cosine_distance(query_vec)
    stmt = (
        select(Message.id, (literal(1.0) - distance).label("sim"))
        .where(Message.embedding.is_not(None), Message.status == "done", Message.role.in_(roles))
        .order_by(distance)
        .limit(limit)
    )
    if exclude_conversation is not None:
        stmt = stmt.where(Message.conversation_id != exclude_conversation)
    async with session_scope() as db:
        return [(row[0], float(row[1])) for row in (await db.execute(stmt)).all()]


HIT_CHARS = 4000  # search results and recalled snippets show far less; never read whole messages for them


async def _text_ids(query: str, limit: int, exclude_conversation: int | None, roles: tuple[str, ...]) -> list[tuple[int, float]]:
    tsquery = func.websearch_to_tsquery("english", query)
    rank = func.ts_rank_cd(Message.tsv, tsquery)
    stmt = (
        select(Message.id, cast(rank, Float).label("rank"))
        .where(Message.tsv.op("@@")(tsquery), Message.status == "done", Message.role.in_(roles))
        .order_by(rank.desc(), Message.id.desc())  # equal ranks keep their order from page to page
        .limit(limit)
    )
    if exclude_conversation is not None:
        stmt = stmt.where(Message.conversation_id != exclude_conversation)
    async with session_scope() as db:
        return [(row[0], float(row[1])) for row in (await db.execute(stmt)).all()]


async def hybrid_search(
    query: str,
    *,
    limit: int = 20,
    exclude_conversation: int | None = None,
    roles: tuple[str, ...] = ("user", "assistant"),
    min_similarity: float = 0.0,
) -> tuple[list[Hit], str]:
    """Reciprocal Rank Fusion of pgvector cosine ranking and full-text ranking."""
    query = query.strip()
    if not query:
        return [], "empty"
    engine = "hybrid"
    vector_hits: list[tuple[int, float]] = []
    try:
        query_vec = await state().embedder.embed_query(query)
        vector_hits = [hit for hit in await _vector_ids(query_vec, limit * 3, exclude_conversation, roles) if hit[1] >= min_similarity]
    except EmbeddingUnavailable as exc:
        log.info("semantic search degraded to full-text: %s", exc)
        engine = "fulltext"
    text_hits = await _text_ids(query, limit * 3, exclude_conversation, roles)
    if not vector_hits and engine == "hybrid":
        engine = "fulltext" if text_hits else "hybrid"
    scores: dict[int, float] = {}
    sims: dict[int, float] = {}
    ranks: dict[int, float] = {}
    for position, (message_id, sim) in enumerate(vector_hits):
        scores[message_id] = scores.get(message_id, 0.0) + 1.0 / (60 + position)
        sims[message_id] = sim
    for position, (message_id, rank) in enumerate(text_hits):
        scores[message_id] = scores.get(message_id, 0.0) + 1.0 / (60 + position)
        ranks[message_id] = rank
    if not scores:
        return [], engine
    top_ids = [mid for mid, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]]
    async with session_scope() as db:  # one query for all rows (no N+1)
        rows = (
            await db.execute(
                select(Message.id, Message.conversation_id, Conversation.title, Conversation.mode, Message.role,
                       func.left(Message.content, HIT_CHARS), Message.created_at)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Message.id.in_(top_ids))
            )
        ).all()
    by_id = {row[0]: row for row in rows}
    hits: list[Hit] = []
    for message_id in top_ids:
        row = by_id.get(message_id)
        if row is None:
            continue
        hits.append(Hit(row[0], row[1], row[2], row[3], row[4], row[5], row[6], scores[message_id],
                        sims.get(message_id), ranks.get(message_id)))
    return hits, engine


async def recall(query: str, exclude_conversation: int | None, limit: int = 6, min_similarity: float = 0.5) -> list[Hit]:
    """Relevant snippets from *other* conversations for the prompt (semantic only, high precision)."""
    try:
        query_vec = await state().embedder.embed_query(query)
    except EmbeddingUnavailable:
        return []
    ids = [hit for hit in await _vector_ids(query_vec, limit * 2, exclude_conversation, ("user", "assistant")) if hit[1] >= min_similarity]
    if not ids:
        return []
    sims = dict(ids)
    async with session_scope() as db:
        rows = (
            await db.execute(
                select(Message.id, Message.conversation_id, Conversation.title, Conversation.mode, Message.role,
                       func.left(Message.content, HIT_CHARS), Message.created_at)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(Message.id.in_(list(sims)))
            )
        ).all()
    hits = [Hit(r[0], r[1], r[2], r[3], r[4], r[5], r[6], sims[r[0]], sims[r[0]]) for r in rows]
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:limit]


def recall_prompt(hits: list[Hit], budget_chars: int = 1800) -> str:
    if not hits:
        return ""
    lines: list[str] = []
    used = 0
    for hit in hits:
        snippet = truncate_chars(" ".join(hit.content.split()), 280)
        line = f"- [{hit.created_at:%Y-%m-%d}, {hit.mode} \"{truncate_chars(hit.conversation_title, 40)}\"] {hit.role}: {snippet}"
        if used + len(line) > budget_chars:
            break
        lines.append(line)
        used += len(line)
    return "Possibly relevant memories from earlier conversations (use only if helpful; don't quote them verbatim):\n" + "\n".join(lines)


# ----------------------------------------------------------- LLM extraction
EXTRACT_SYSTEM = (
    "Extract durable personal facts about the user from their message: preferences, people in their life, "
    "plans with dates, health, work or study situation. Return JSON: {\"facts\": [{\"topic\": short_snake_case, "
    "\"kind\": one of health|travel|work|event|mood|education|life|finance|preference|people, \"text\": one sentence}]}. "
    "Return {\"facts\": []} if there is nothing durable. TASK_ID: memory_extract"
)


@handler("memory.extract")
async def extract_job(ctx: JobContext) -> dict[str, Any]:
    text = ctx.payload.get("text", "")
    message_id = ctx.payload.get("message_id")
    keys = await record_facts(text, message_id)
    llm_facts = 0
    if ctx.payload.get("use_llm") and len(text) > 40:
        try:
            data, _ = await state().router.complete_json(
                [ChatMessage("system", EXTRACT_SYSTEM), ChatMessage("user", truncate_chars(text, 2000))],
                route="general", max_tokens=300, only=["gemma"],
            )
            now = datetime.now(UTC)
            facts = (data or {}).get("facts", []) if isinstance(data, dict) else []
            async with session_scope() as db:
                for item in facts[:5]:
                    if not isinstance(item, dict) or not item.get("text"):
                        continue
                    topic = str(item.get("topic", "profile"))[:64]
                    if topic in TOPIC_BY_KEY:
                        continue  # lexicon already covers these
                    db.add(MemoryFact(kind=str(item.get("kind", "preference"))[:32], topic=f"llm:{topic}",
                                      text=truncate_chars(str(item["text"]), 300), source_message_id=message_id,
                                      confidence=0.6, expires_at=now + timedelta(days=90)))
                    llm_facts += 1
        except Exception as exc:  # extraction is best-effort
            log.debug("LLM fact extraction skipped: %s", exc)
    return {"topics": keys, "llm_facts": llm_facts}


async def stats() -> dict[str, int]:
    async with session_scope() as db:
        row = (
            await db.execute(
                select(
                    select(func.count(Message.id)).scalar_subquery(),
                    select(func.count(Message.id)).where(Message.embedding.is_not(None)).scalar_subquery(),
                    select(func.count(MemoryFact.id)).where(and_(MemoryFact.dismissed.is_(False))).scalar_subquery(),
                )
            )
        ).one()
    return {"messages": row[0], "embedded": row[1], "facts": row[2]}
