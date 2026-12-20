import type { EmbeddingSearchResult } from '@tiktok-intel/shared';
import { bufferToEmbedding } from './embed';

/**
 * Compute cosine similarity between two Float32Arrays.
 */
export function cosineSimilarity(a: Float32Array, b: Float32Array): number {
  let dot = 0, normA = 0, normB = 0;
  for (let i = 0; i < a.length; i++) {
    dot += a[i] * b[i];
    normA += a[i] * a[i];
    normB += b[i] * b[i];
  }
  const denom = Math.sqrt(normA) * Math.sqrt(normB);
  return denom === 0 ? 0 : dot / denom;
}

/**
 * Search for the most similar embeddings to a query vector.
 * Brute-force cosine similarity — fast enough for <100K vectors.
 */
export function searchSimilar(
  queryEmbedding: Float32Array,
  candidates: Array<{ videoId: string; embedding: Buffer; sourceText: string }>,
  topK = 10,
  minSimilarity = 0.3
): EmbeddingSearchResult[] {
  const scored: EmbeddingSearchResult[] = [];

  for (const candidate of candidates) {
    const candidateVec = bufferToEmbedding(candidate.embedding);
    const similarity = cosineSimilarity(queryEmbedding, candidateVec);

    if (similarity >= minSimilarity) {
      scored.push({
        videoId: candidate.videoId,
        similarity: Math.round(similarity * 1000) / 1000,
        sourceText: candidate.sourceText,
      });
    }
  }

  return scored
    .sort((a, b) => b.similarity - a.similarity)
    .slice(0, topK);
}
