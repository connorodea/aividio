import type { TikTokVideo } from '@tiktok-intel/shared';
import { formatNumber, formatPercentage, calculateEngagement } from '@tiktok-intel/shared';

export const VIDEO_ANALYSIS_PROMPT_VERSION = 'video-analysis-v1.0.0';

export function buildVideoAnalysisPrompt(video: TikTokVideo): string {
  const engagement = calculateEngagement(video);

  return `You are an expert TikTok creative strategist and performance analyst. Analyze this TikTok video's metadata to understand WHY it performed the way it did.

## Video Metadata

- **Description**: ${video.description || '(no description)'}
- **Hashtags**: ${video.hashtags.length > 0 ? video.hashtags.map(h => `#${h}`).join(' ') : '(none)'}
- **Music**: "${video.music.title}" by ${video.music.author} ${video.music.isOriginal ? '(original sound)' : ''}
- **Duration**: ${video.durationSeconds}s
- **Posted**: ${new Date(video.createdAt * 1000).toISOString().split('T')[0]}

## Performance Metrics

- **Views**: ${formatNumber(video.views)}
- **Likes**: ${formatNumber(video.likes)} (${formatPercentage(engagement.likesPerView)} of views)
- **Shares**: ${formatNumber(video.shares)} (${formatPercentage(engagement.sharesPerView)} of views)
- **Comments**: ${formatNumber(video.comments)} (${formatPercentage(engagement.commentsPerView)} of views)
- **Engagement Tier**: ${engagement.tier}

## Author Context

- **Username**: @${video.author.username}
- **Followers**: ${formatNumber(video.author.followers)}
- **Verified**: ${video.author.verified ? 'Yes' : 'No'}

## Analysis Guidelines

Engagement benchmarks:
- Likes/views > 4% = strong, > 8% = viral
- Shares/views > 1% = high virality, > 2% = exceptional
- Comments/views > 0.5% = high discussion, > 1% = controversial or deeply engaging

For hook analysis: Based on the description text and hashtags, identify the hook technique used in the first few seconds. The description often mirrors or hints at the hook.

For content format: Infer from the description, hashtags, duration, and music choice what type of content this is.

For persuasion techniques: Look for social proof, scarcity, authority, reciprocity, FOMO, or other influence patterns in the description and hashtag strategy.`;
}

/**
 * Tool schema for Claude structured output.
 * Forces the response into our VideoAnalysis shape.
 */
export const VIDEO_ANALYSIS_TOOL = {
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
            enum: ['question', 'shock', 'curiosity_gap', 'bold_claim', 'visual', 'story', 'pov', 'unknown'],
            description: 'The hook technique used in the first 3 seconds',
          },
          text: {
            type: 'string' as const,
            description: 'The actual hook text or description of the hook (first 1-2 lines of the description or inferred opening)',
          },
          effectiveness: {
            type: 'number' as const,
            description: 'Hook effectiveness score from 1-10 based on engagement metrics and technique quality',
          },
        },
        required: ['type', 'text', 'effectiveness'],
      },
      structure: {
        type: 'object' as const,
        properties: {
          format: {
            type: 'string' as const,
            enum: ['tutorial', 'storytime', 'comparison', 'transformation', 'day_in_life', 'review', 'duet', 'stitch', 'skit', 'testimonial', 'ugc', 'other'],
            description: 'Content format/structure',
          },
          pacing: {
            type: 'string' as const,
            enum: ['fast', 'medium', 'slow'],
            description: 'Pacing based on duration and content density',
          },
          ctaType: {
            type: 'string' as const,
            enum: ['link_in_bio', 'comment_cta', 'direct_url', 'app_download', 'follow_cta', 'soft_sell', 'none'],
            description: 'Type of call-to-action',
          },
          ctaPlacement: {
            type: 'string' as const,
            enum: ['beginning', 'middle', 'end', 'none'],
            description: 'Where the CTA appears in the video',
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
            description: 'Emotional tones present (e.g., humorous, inspiring, urgent, relatable)',
          },
          persuasionTechniques: {
            type: 'array' as const,
            items: { type: 'string' as const },
            description: 'Persuasion techniques used (e.g., social proof, scarcity, authority, FOMO)',
          },
          targetDemographic: {
            type: 'string' as const,
            description: 'Inferred target audience (e.g., "Gen Z women interested in skincare")',
          },
          productIntegration: {
            type: 'string' as const,
            enum: ['native', 'obvious', 'none'],
            description: 'How naturally a product/service is integrated',
          },
        },
        required: ['emotionalTone', 'persuasionTechniques', 'targetDemographic', 'productIntegration'],
      },
    },
    required: ['hook', 'structure', 'contentSignals'],
  },
};
