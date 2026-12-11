// AudioWorklet: microphone -> 16 kHz mono frames (20 ms) with RMS, posted to the main thread.
// Box-filter decimation is plenty for speech recognition and keeps the audio thread cheap.
class NyxMicProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    this.targetRate = opts.targetRate || 16000;
    this.ratio = sampleRate / this.targetRate;
    this.frameSize = Math.round(this.targetRate * 0.02);
    this.frame = new Float32Array(this.frameSize);
    this.filled = 0;
    this.acc = 0;
    this.count = 0;
    this.phase = 0;
    this.enabled = true;
    this.port.onmessage = (event) => {
      if (event.data && event.data.type === "enable") this.enabled = !!event.data.value;
    };
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || !this.enabled) return true;
    const left = input[0];
    const right = input[1];
    for (let i = 0; i < left.length; i += 1) {
      const sample = right ? (left[i] + right[i]) * 0.5 : left[i];
      this.acc += sample;
      this.count += 1;
      this.phase += 1;
      if (this.phase >= this.ratio) {
        this.phase -= this.ratio;
        this.frame[this.filled] = this.acc / this.count;
        this.filled += 1;
        this.acc = 0;
        this.count = 0;
        if (this.filled === this.frameSize) {
          let energy = 0;
          for (let j = 0; j < this.frameSize; j += 1) energy += this.frame[j] * this.frame[j];
          const pcm = this.frame;
          this.port.postMessage({ rms: Math.sqrt(energy / this.frameSize), pcm }, [pcm.buffer]);
          this.frame = new Float32Array(this.frameSize);
          this.filled = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor("nyx-mic", NyxMicProcessor);
