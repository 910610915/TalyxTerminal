/* Decode any browser-supported audio file (MP3/WAV/OGG/M4A/...) via Web Audio API and encode
   standard 16-bit signed little-endian PCM WAV bytes (base64) for Chart's backend sound engine. */

const MAX_DURATION_SECONDS = 60;
const MAX_SAMPLE_RATE = 22_050;

export function encodeAudioBufferToWav(buffer: AudioBuffer): Uint8Array {
  // Downmix to mono and cap at 22,050 Hz so even a full 60s clip stays ~2.65 MB (well below the 5 MB backend cap).
  const sampleRate = Math.min(MAX_SAMPLE_RATE, Math.max(8_000, Math.round(buffer.sampleRate)));
  const srcChannels = Math.max(1, buffer.numberOfChannels);
  const channels = 1;
  const maxFrames = Math.min(buffer.length, Math.floor(buffer.sampleRate * MAX_DURATION_SECONDS));
  if (maxFrames <= 0) throw new Error("Audio file contains no samples");

  const ratio = buffer.sampleRate / sampleRate;
  const outFrames = ratio === 1 ? maxFrames : Math.max(1, Math.floor(maxFrames / ratio));
  const dataBytes = outFrames * channels * 2;
  const out = new ArrayBuffer(44 + dataBytes);
  const view = new DataView(out);

  const writeStr = (offset: number, text: string) => {
    for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
  };
  writeStr(0, "RIFF");
  view.setUint32(4, 36 + dataBytes, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, channels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * channels * 2, true);
  view.setUint16(32, channels * 2, true);
  view.setUint16(34, 16, true);
  writeStr(36, "data");
  view.setUint32(40, dataBytes, true);

  const channelData: Float32Array[] = [];
  for (let ch = 0; ch < srcChannels; ch++) channelData.push(buffer.getChannelData(ch));

  let offset = 44;
  for (let i = 0; i < outFrames; i++) {
    const srcIdx = ratio === 1 ? i : Math.min(maxFrames - 1, Math.floor(i * ratio));
    let mixed = 0;
    for (let ch = 0; ch < srcChannels; ch++) mixed += channelData[ch][srcIdx];
    const sample = Math.max(-1, Math.min(1, mixed / srcChannels));
    view.setInt16(offset, sample < 0 ? Math.round(sample * 0x8000) : Math.round(sample * 0x7fff), true);
    offset += 2;
  }
  return new Uint8Array(out);
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

export async function fileToWavBase64(file: File): Promise<string> {
  const AudioCtx = window.AudioContext ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!AudioCtx) throw new Error("Audio decoding is not supported in this browser");
  const raw = await file.arrayBuffer();
  const ctx = new AudioCtx();
  try {
    const decoded = await ctx.decodeAudioData(raw.slice(0));
    const wav = encodeAudioBufferToWav(decoded);
    return bytesToBase64(wav);
  } finally {
    await ctx.close().catch(() => undefined);
  }
}
