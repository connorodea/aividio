import { getOpenAIClient } from '../openai-client';
import type { TikTokVideo, VideoAnalysis } from '@tiktok-intel/shared';

/**
 * Generate an embedding for a text string using OpenAI text-embedding-3-small.
 * Returns a Float32Array of 1536 dimensions.
 */
export async function embedText(
  text: string,
  options: { apiKey: string; model?: string }
): Promise<Float32Array> {
  const openai = getOpenAIClient(options.apiKey);
  const response = await openai.embeddings.create({
    model: options.model || 'text-embedding-3-small',
    input: text,
  });
  return new Float32Array(response.data[0].embedding);
}

/**
 * Batch embed multiple texts (OpenAI supports up to 2048 in one call).
 */
export async function embedTexts(
  texts: string[],
  options: { apiKey: string; model?: string }
): Promise<Float32Array[]> {
  const openai = getOpenAIClient(options.apiKey);
  const batchSize = 100; // conservative batch size
  const results: Float32Array[] = [];

  for (let i = 0; i < texts.length; i += batchSize) {
    const batch = texts.slice(i, i + batchSize);
    const response = await openai.embeddings.create({
      model: options.model || 'text-embedding-3-small',
      input: batch,
    });
    for (const item of response.data) {
      results.push(new Float32Array(item.embedding));
    }
  }

  return results;
}

/**
 * Build the text to embed for a video.
 * Combines description + hashtags + analysis summary if available.
 */
export function buildEmbeddingText(
  video: TikTokVideo,
  analysis?: VideoAnalysis
): string {
  const parts: string[] = [];

  if (video.description) {
    parts.push(`Description: ${video.description}`);
  }
  if (video.hashtags.length > 0) {
    parts.push(`Hashtags: ${video.hashtags.map(h => `#${h}`).join(' ')}`);
  }
  if (video.music.title) {
    parts.push(`Music: "${video.music.title}" by ${video.music.author}`);
  }

  if (analysis) {
    parts.push(`Hook: ${analysis.hook.type} - "${analysis.hook.text}"`);
    parts.push(`Format: ${analysis.structure.format}`);
    parts.push(`CTA: ${analysis.structure.ctaType}`);
    if (analysis.contentSignals.emotionalTone.length > 0) {
      parts.push(`Tone: ${analysis.contentSignals.emotionalTone.join(', ')}`);
    }
    parts.push(`Audience: ${analysis.contentSignals.targetDemographic}`);
    parts.push(`Engagement: ${analysis.engagement.tier}`);
  }

  return parts.join('\n');
}

/**
 * Convert Float32Array to Buffer for SQLite storage.
 */
export function embeddingToBuffer(embedding: Float32Array): Buffer {
  return Buffer.from(embedding.buffer, embedding.byteOffset, embedding.byteLength);
}

/**
 * Convert Buffer from SQLite back to Float32Array.
 */
export function bufferToEmbedding(buf: Buffer): Float32Array {
  const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
  return new Float32Array(ab);
}
