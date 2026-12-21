// Core AI chains
export { analyzeVideo } from './chains/analyze-video';
export { analyzeTrend } from './chains/analyze-trend';
export { generateBrief, generateHooks, generateIntelligentBrief } from './chains/generate-brief';
export { getOpenAIClient, callWithTool } from './openai-client';

// Scoring engine
export { computeScoringMatrix, computeCorrelations, generateFormulas } from './scoring';
export { extractDimensions, getDurationBucket, getMusicType, buildMusicCounts } from './scoring';

// Embeddings
export { embedText, embedTexts, buildEmbeddingText, embeddingToBuffer, bufferToEmbedding } from './embeddings';
export { cosineSimilarity, searchSimilar } from './embeddings';

// Intelligence layer
export { queryIntelligence, type IntelligenceRepos } from './intelligence';

// Vision
export { downloadThumbnail, downloadThumbnails, analyzeThumbnail, type ThumbnailAnalysis } from './vision';
