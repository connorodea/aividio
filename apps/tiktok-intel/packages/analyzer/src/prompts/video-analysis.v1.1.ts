import type { TikTokVideo } from '@tiktok-intel/shared';
import { formatNumber, formatPercentage, calculateEngagement } from '@tiktok-intel/shared';

export const VIDEO_ANALYSIS_V11_PROMPT_VERSION = 'video-analysis-v1.1.0';

export function buildVideoAnalysisPromptV11(video: TikTokVideo): string {
  const engagement = calculateEngagement(video);
  const followerRatio = video.author.followers > 0 ? video.views / video.author.followers : 0;

  return `You are an elite TikTok ad creative analyst. Your job is to reverse-engineer WHY this video performed the way it did and determine if/how this creative approach can be replicated for paid advertising.

## Video Metadata

- **Description**: ${video.description || '(no description)'}
- **Hashtags**: ${video.hashtags.length > 0 ? video.hashtags.map(h => `#${h}`).join(' ') : '(none)'}
- **Music**: "${video.music.title}" by ${video.music.author} ${video.music.isOriginal ? '(original sound)' : '(licensed/trending sound)'}
- **Duration**: ${video.durationSeconds}s
- **Posted**: ${video.createdAt > 0 ? new Date(video.createdAt * 1000).toISOString().split('T')[0] : 'unknown'}

## Performance Metrics

- **Views**: ${formatNumber(video.views)}
- **Likes**: ${formatNumber(video.likes)} (${formatPercentage(engagement.likesPerView)} of views)
- **Shares**: ${formatNumber(video.shares)} (${formatPercentage(engagement.sharesPerView)} of views)
- **Comments**: ${formatNumber(video.comments)} (${formatPercentage(engagement.commentsPerView)} of views)
- **Engagement Tier**: ${engagement.tier}
- **Views/Followers Ratio**: ${followerRatio > 0 ? followerRatio.toFixed(1) + 'x' : 'unknown'} (>10x suggests algorithmic boost)

## Author Context

- **Username**: @${video.author.username}
- **Followers**: ${formatNumber(video.author.followers)}
- **Verified**: ${video.author.verified ? 'Yes' : 'No'}
- **Total Likes on Profile**: ${formatNumber(video.author.totalLikes)}

## Analysis Framework

**Hook Analysis**: The first 3 seconds determine if someone watches. The description text usually mirrors or hints at the hook. Classify the technique and assess its stopping power.

**Ad vs Organic Detection**: Look for these paid ad signals:
- Spark Ads markers (promoted organic content)
- Product placement or brand mentions in description
- "Link in bio", "Use code", "Download now" language
- Professional production quality signals in description
- Hashtags like #ad #sponsored #partner #gifted
If no ad signals, it's organic — which means this creative style resonated WITHOUT paid push.

**Virality Prediction**: A views/followers ratio > 10x suggests algorithmic distribution (the content broke out of the creator's existing audience). High shares relative to views indicate pass-along virality. High comments relative to views indicate debate/controversy virality.

**Replicability**: Score how easy it is for a brand to replicate this creative approach. A person talking to camera with trending sound = highly replicable. A complex stunt = low replicability.

Engagement benchmarks:
- Likes/views > 4% = strong, > 8% = viral
- Shares/views > 1% = high virality, > 2% = exceptional
- Comments/views > 0.5% = high discussion, > 1% = controversial/deeply engaging`;
}

export const VIDEO_ANALYSIS_V11_TOOL = {
  name: 'save_video_analysis',
  description: 'Save the structured analysis of a TikTok video',
  input_schema: {
    type: 'object' as const,
    properties: {
      hook: {
        type: 'object' as const,
        properties: {
          type: {
            type: 'string' as const,
            enum: ['question', 'shock', 'curiosity_gap', 'bold_claim', 'visual', 'story', 'pov', 'challenge', 'unknown'],
            description: 'The hook technique used in the first 3 seconds',
          },
          text: {
            type: 'string' as const,
            description: 'The actual hook text/opening line (first 1-2 lines of description or inferred opening)',
          },
          effectiveness: {
            type: 'number' as const,
            description: 'Hook effectiveness 1-10 based on engagement data and technique quality',
          },
        },
        required: ['type', 'text', 'effectiveness'],
      },
      structure: {
        type: 'object' as const,
        properties: {
          format: {
            type: 'string' as const,
            enum: ['tutorial', 'storytime', 'comparison', 'transformation', 'day_in_life', 'review', 'duet', 'stitch', 'skit', 'testimonial', 'ugc', 'motivation', 'lifehack', 'other'],
            description: 'Content format/structure type',
          },
          pacing: {
            type: 'string' as const,
            enum: ['fast', 'medium', 'slow'],
          },
          ctaType: {
            type: 'string' as const,
            enum: ['link_in_bio', 'comment_cta', 'direct_url', 'app_download', 'follow_cta', 'soft_sell', 'none'],
          },
          ctaPlacement: {
            type: 'string' as const,
            enum: ['beginning', 'middle', 'end', 'none'],
          },
        },
        required: ['format', 'pacing', 'ctaType', 'ctaPlacement'],
      },
      contentSignals: {
        type: 'object' as const,
        properties: {
          emotionalTone: {
            type: 'array' as const,
            items: { type: 'string' as const },
            description: 'Emotional tones (humorous, inspiring, urgent, relatable, aspirational, shocking, educational)',
          },
          persuasionTechniques: {
            type: 'array' as const,
            items: { type: 'string' as const },
            description: 'Persuasion techniques (social_proof, scarcity, authority, reciprocity, FOMO, curiosity, before_after, pain_point)',
          },
          targetDemographic: {
            type: 'string' as const,
            description: 'Inferred target audience with age range, gender, and interest',
          },
          productIntegration: {
            type: 'string' as const,
            enum: ['native', 'obvious', 'none'],
          },
        },
        required: ['emotionalTone', 'persuasionTechniques', 'targetDemographic', 'productIntegration'],
      },
      adSignals: {
        type: 'object' as const,
        properties: {
          isLikelyAd: {
            type: 'boolean' as const,
            description: 'Whether this appears to be a paid ad or sponsored content',
          },
          adIndicators: {
            type: 'array' as const,
            items: { type: 'string' as const },
            description: 'Specific signals that suggest this is an ad (e.g., "link in bio CTA", "#ad hashtag", "product placement")',
          },
          adFormat: {
            type: 'string' as const,
            enum: ['spark_ad', 'ugc_ad', 'influencer_ad', 'brand_direct', 'organic', 'unclear'],
            description: 'The type of ad format if it is an ad, or "organic" if not',
          },
        },
        required: ['isLikelyAd', 'adIndicators', 'adFormat'],
      },
      viralityFactors: {
        type: 'object' as const,
        properties: {
          primaryDriver: {
            type: 'string' as const,
            enum: ['algorithm', 'shareability', 'controversy', 'trend_riding', 'creator_audience', 'production_quality', 'relatability', 'novelty'],
            description: 'The main factor driving this videos performance',
          },
          replicabilityScore: {
            type: 'number' as const,
            description: 'How easy is it for a brand to replicate this creative approach (1=impossible, 10=trivial)',
          },
          keyTakeaway: {
            type: 'string' as const,
            description: 'One sentence summary of the most actionable insight from this video for someone creating ads',
          },
        },
        required: ['primaryDriver', 'replicabilityScore', 'keyTakeaway'],
      },
    },
    required: ['hook', 'structure', 'contentSignals', 'adSignals', 'viralityFactors'],
  },
};
