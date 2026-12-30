import type { IntelligenceContext, ScoringDimensions, TikTokVideo, VideoAnalysis, CreativeFormula, EmbeddingSearchResult } from '@tiktok-intel/shared';
import { searchSimilar } from '../embeddings/search';
import { embedText } from '../embeddings/embed';

export interface IntelligenceQueryOptions {
  apiKey: string;
  niche?: string;
  product?: string;
  semanticQuery?: string;
  constraints?: Partial<ScoringDimensions>;
  topFormulas?: number;
  topExamples?: number;
  minConfidence?: number;
}

/**
 * Repositories interface — passed in by the CLI to avoid circular deps.
 */
export interface IntelligenceRepos {
  getTopFormulas(limit: number, minConfidence: number): CreativeFormula[];
  getAllEmbeddings(sourceType: string): Array<{ videoId: string; embedding: Buffer; sourceText: string }>;
  getVideoById(id: string): TikTokVideo | null;
  getAnalysisForVideo(videoId: string): VideoAnalysis | null;
}

/**
 * Query the intelligence layer for brief generation context.
 * Combines statistical formulas + semantic search results.
 */
export async function queryIntelligence(
  repos: IntelligenceRepos,
  options: IntelligenceQueryOptions
): Promise<IntelligenceContext> {
  // 1. Get top creative formulas
  const topFormulas = repos.getTopFormulas(
    options.topFormulas || 5,
    options.minConfidence || 0.3
  );

  // 2. Correlations placeholder (populated from scoring cache at CLI level)
  const correlations: IntelligenceContext['correlations'] = [];

  // 3. Semantic search for relevant examples
  let relevantExamples: EmbeddingSearchResult[] = [];

  const query = options.semanticQuery || options.product || options.niche;
  if (query) {
    const allEmbeddings = repos.getAllEmbeddings('combined');

    if (allEmbeddings.length > 0) {
      const queryEmbedding = await embedText(query, { apiKey: options.apiKey });
      const searchResults = searchSimilar(
        queryEmbedding,
        allEmbeddings,
        options.topExamples || 10,
        0.2
      );

      // Hydrate with video and analysis data
      for (const result of searchResults) {
        const video = repos.getVideoById(result.videoId);
        const analysis = repos.getAnalysisForVideo(result.videoId);
        relevantExamples.push({
          ...result,
          video: video || undefined,
          analysis: analysis || undefined,
        });
      }
    }
  }

  return { topFormulas, correlations, relevantExamples };
}
