// ── Core TikTok Data Types ──

export interface TikTokAuthor {
  id: string;
  username: string;
  nickname: string;
  bio: string;
  followers: number;
  following: number;
  totalLikes: number;
  videoCount: number;
  verified: boolean;
  avatarUrl: string;
}

export interface TikTokMusic {
  id: string;
  title: string;
  author: string;
  isOriginal: boolean;
  duration: number;
  playUrl: string;
  coverUrl: string;
}

export interface TikTokVideo {
  id: string;
  description: string;
  hashtags: string[];
  mentions: string[];
  author: TikTokAuthor;
  music: TikTokMusic;
  views: number;
  likes: number;
  shares: number;
  comments: number;
  durationSeconds: number;
  createdAt: number; // Unix timestamp
  videoUrl: string;
  thumbnailUrl: string;
  webUrl: string;
  scrapedAt: string; // ISO 8601
  source: ScrapingSource;
  rawJson?: string;
}

export type ScrapingSource = 'ensembledata' | 'tikhub' | 'playwright' | 'manual';

// ── Analysis Types ──

export type HookType =
  | 'question'
  | 'shock'
  | 'curiosity_gap'
  | 'bold_claim'
  | 'visual'
  | 'story'
  | 'pov'
  | 'unknown';

export type ContentFormat =
  | 'tutorial'
  | 'storytime'
  | 'comparison'
  | 'transformation'
  | 'day_in_life'
  | 'review'
  | 'duet'
  | 'stitch'
  | 'skit'
  | 'testimonial'
  | 'ugc'
  | 'motivation'
  | 'lifehack'
  | 'other';

export type CtaType =
  | 'link_in_bio'
  | 'comment_cta'
  | 'direct_url'
  | 'app_download'
  | 'follow_cta'
  | 'soft_sell'
  | 'none';

export type EngagementTier = 'viral' | 'strong' | 'average' | 'underperforming';

export interface EngagementMetrics {
  likesPerView: number;
  sharesPerView: number;
  commentsPerView: number;
  tier: EngagementTier;
}

export interface VideoAnalysis {
  videoId: string;
  hook: {
    type: HookType;
    text: string;
    effectiveness: number; // 1-10
  };
  structure: {
    format: ContentFormat;
    pacing: 'fast' | 'medium' | 'slow';
    ctaType: CtaType;
    ctaPlacement: 'beginning' | 'middle' | 'end' | 'none';
  };
  contentSignals: {
    emotionalTone: string[];
    persuasionTechniques: string[];
    targetDemographic: string;
    productIntegration: 'native' | 'obvious' | 'none';
  };
  engagement: EngagementMetrics;
  adSignals?: {
    isLikelyAd: boolean;
    adIndicators: string[];
    adFormat: 'spark_ad' | 'ugc_ad' | 'influencer_ad' | 'brand_direct' | 'organic' | 'unclear';
  };
  viralityFactors?: {
    primaryDriver: string;
    replicabilityScore: number;
    keyTakeaway: string;
  };
  model: string;
  promptVersion: string;
  analyzedAt: string;
}

export interface TrendAnalysis {
  niche: string;
  hashtag?: string;
  videoCount: number;
  dateRange: { from: string; to: string };
  dominantFormats: Array<{ format: ContentFormat; percentage: number }>;
  topHookPatterns: Array<{ type: HookType; avgEngagement: number; count: number }>;
  musicTrends: Array<{ title: string; author: string; useCount: number; velocity: 'rising' | 'peaking' | 'declining' }>;
  contentGaps: string[];
  saturationSignal: 'rising' | 'peaking' | 'declining' | 'saturated';
  model: string;
  promptVersion: string;
  analyzedAt: string;
}

// ── Creative Brief Types ──

export interface CreativeBrief {
  id?: number;
  niche: string;
  product: string;
  sourceVideoIds: string[];
  hook: {
    script: string;
    type: HookType;
    durationSeconds: number;
  };
  body: Array<{
    scene: number;
    description: string;
    durationSeconds: number;
    textOverlay?: string;
  }>;
  cta: {
    type: CtaType;
    script: string;
    placement: 'beginning' | 'middle' | 'end';
  };
  music: {
    recommendation: string;
    reasoning: string;
  };
  hashtags: {
    trending: string[];
    niche: string[];
    branded: string[];
  };
  abVariant: {
    change: string;
    reasoning: string;
  };
  totalDurationSeconds: number;
  model: string;
  promptVersion: string;
  createdAt: string;
}

// ── Intelligence Layer Types ──

export type DurationBucket = '0-10' | '10-15' | '15-25' | '25-45' | '45-60' | '60+';
export type MusicType = 'original' | 'trending' | 'other';

export interface ScoringDimensions {
  hookType?: HookType;
  contentFormat?: ContentFormat;
  durationBucket?: DurationBucket;
  musicType?: MusicType;
  pacing?: 'fast' | 'medium' | 'slow';
  ctaType?: CtaType;
}

export interface ScoringResult {
  dimensions: ScoringDimensions;
  sampleCount: number;
  avgViews: number;
  avgLikesPerView: number;
  avgSharesPerView: number;
  avgCommentsPerView: number;
  viralCount: number;
  strongCount: number;
  avgEngagementScore: number;
  confidence: number;
}

export interface CreativeFormula {
  id?: number;
  formula: string;
  hookType: HookType;
  contentFormat: ContentFormat;
  durationBucket: DurationBucket;
  musicType: MusicType;
  pacing?: string;
  ctaType?: CtaType;
  engagementMultiplier: number;
  sampleCount: number;
  confidence: number;
  viralRate: number;
  computedAt: string;
}

export interface CorrelationResult {
  attribute: string;
  value: string;
  engagementImpact: number;
  viralRate: number;
  sampleCount: number;
  confidence: number;
}

export interface EmbeddingSearchResult {
  videoId: string;
  similarity: number;
  sourceText: string;
  video?: TikTokVideo;
  analysis?: VideoAnalysis;
}

export interface IntelligenceContext {
  topFormulas: CreativeFormula[];
  correlations: CorrelationResult[];
  relevantExamples: EmbeddingSearchResult[];
}

// ── Config Types ──

export interface AppConfig {
  tiktokApiKey: string;
  tiktokApiProvider: 'ensembledata' | 'tikhub';
  openaiApiKey: string;
  proxyUrl?: string;
  dataDir: string;
}

// ── Scraper Provider Interface ──

export interface ScrapeOptions {
  limit: number;
  since?: number; // Unix timestamp
  sort?: 'views' | 'likes' | 'shares' | 'recent';
  region?: string;
}

export interface ScrapeResult {
  videos: TikTokVideo[];
  hasMore: boolean;
  cursor?: string;
  source: ScrapingSource;
}
