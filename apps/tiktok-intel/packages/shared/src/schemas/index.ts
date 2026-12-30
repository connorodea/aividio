import { z } from 'zod';

// ── Zod Schemas for Runtime Validation ──

export const TikTokAuthorSchema = z.object({
  id: z.string(),
  username: z.string(),
  nickname: z.string(),
  bio: z.string().default(''),
  followers: z.number().int().min(0),
  following: z.number().int().min(0),
  totalLikes: z.number().int().min(0),
  videoCount: z.number().int().min(0),
  verified: z.boolean(),
  avatarUrl: z.string().url().or(z.literal('')),
});

export const TikTokMusicSchema = z.object({
  id: z.string(),
  title: z.string(),
  author: z.string(),
  isOriginal: z.boolean(),
  duration: z.number().min(0),
  playUrl: z.string().default(''),
  coverUrl: z.string().default(''),
});

export const ScrapingSourceSchema = z.enum([
  'ensembledata',
  'tikhub',
  'playwright',
  'manual',
]);

export const TikTokVideoSchema = z.object({
  id: z.string(),
  description: z.string().default(''),
  hashtags: z.array(z.string()),
  mentions: z.array(z.string()).default([]),
  author: TikTokAuthorSchema,
  music: TikTokMusicSchema,
  views: z.number().int().min(0),
  likes: z.number().int().min(0),
  shares: z.number().int().min(0),
  comments: z.number().int().min(0),
  durationSeconds: z.number().min(0),
  createdAt: z.number().int(),
  videoUrl: z.string().default(''),
  thumbnailUrl: z.string().default(''),
  webUrl: z.string().default(''),
  scrapedAt: z.string(),
  source: ScrapingSourceSchema,
  rawJson: z.string().optional(),
});

export const ScrapeOptionsSchema = z.object({
  limit: z.number().int().min(1).max(1000).default(50),
  since: z.number().int().optional(),
  sort: z.enum(['views', 'likes', 'shares', 'recent']).optional(),
  region: z.string().default('US'),
});

// ── Analysis Output Schemas (for Claude structured output) ──

export const HookTypeSchema = z.enum([
  'question',
  'shock',
  'curiosity_gap',
  'bold_claim',
  'visual',
  'story',
  'pov',
  'unknown',
]);

export const ContentFormatSchema = z.enum([
  'tutorial',
  'storytime',
  'comparison',
  'transformation',
  'day_in_life',
  'review',
  'duet',
  'stitch',
  'skit',
  'testimonial',
  'ugc',
  'other',
]);

export const CtaTypeSchema = z.enum([
  'link_in_bio',
  'comment_cta',
  'direct_url',
  'app_download',
  'follow_cta',
  'soft_sell',
  'none',
]);

export const EngagementTierSchema = z.enum([
  'viral',
  'strong',
  'average',
  'underperforming',
]);

export const VideoAnalysisSchema = z.object({
  videoId: z.string(),
  hook: z.object({
    type: HookTypeSchema,
    text: z.string(),
    effectiveness: z.number().min(1).max(10),
  }),
  structure: z.object({
    format: ContentFormatSchema,
    pacing: z.enum(['fast', 'medium', 'slow']),
    ctaType: CtaTypeSchema,
    ctaPlacement: z.enum(['beginning', 'middle', 'end', 'none']),
  }),
  contentSignals: z.object({
    emotionalTone: z.array(z.string()),
    persuasionTechniques: z.array(z.string()),
    targetDemographic: z.string(),
    productIntegration: z.enum(['native', 'obvious', 'none']),
  }),
  engagement: z.object({
    likesPerView: z.number(),
    sharesPerView: z.number(),
    commentsPerView: z.number(),
    tier: EngagementTierSchema,
  }),
  model: z.string(),
  promptVersion: z.string(),
  analyzedAt: z.string(),
});

export const CreativeBriefSchema = z.object({
  niche: z.string(),
  product: z.string(),
  sourceVideoIds: z.array(z.string()),
  hook: z.object({
    script: z.string(),
    type: HookTypeSchema,
    durationSeconds: z.number(),
  }),
  body: z.array(
    z.object({
      scene: z.number(),
      description: z.string(),
      durationSeconds: z.number(),
      textOverlay: z.string().optional(),
    })
  ),
  cta: z.object({
    type: CtaTypeSchema,
    script: z.string(),
    placement: z.enum(['beginning', 'middle', 'end']),
  }),
  music: z.object({
    recommendation: z.string(),
    reasoning: z.string(),
  }),
  hashtags: z.object({
    trending: z.array(z.string()),
    niche: z.array(z.string()),
    branded: z.array(z.string()),
  }),
  abVariant: z.object({
    change: z.string(),
    reasoning: z.string(),
  }),
  totalDurationSeconds: z.number(),
  model: z.string(),
  promptVersion: z.string(),
  createdAt: z.string(),
});
