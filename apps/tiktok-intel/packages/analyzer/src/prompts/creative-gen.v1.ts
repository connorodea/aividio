import type { TikTokVideo, VideoAnalysis, TrendAnalysis } from '@tiktok-intel/shared';
import { formatNumber } from '@tiktok-intel/shared';

export const CREATIVE_GEN_PROMPT_VERSION = 'creative-gen-v1.0.0';

export function buildCreativeBriefPrompt(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>,
  opts: { niche: string; product: string }
): string {
  // Build context from top videos and their analyses
  const topVideos = [...videos]
    .sort((a, b) => b.views - a.views)
    .slice(0, 10);

  const videoContext = topVideos.map((v, i) => {
    const analysis = analyses.get(v.id);
    return `${i + 1}. @${v.author.username} — ${formatNumber(v.views)} views, ${formatNumber(v.likes)} likes
   Description: "${v.description.slice(0, 150)}"
   Music: "${v.music.title}" by ${v.music.author}
   Duration: ${v.durationSeconds}s
   ${analysis ? `Hook: ${analysis.hook.type} ("${analysis.hook.text.slice(0, 80)}")
   Format: ${analysis.structure.format} | CTA: ${analysis.structure.ctaType}
   Tone: ${analysis.contentSignals.emotionalTone.join(', ')}` : ''}`;
  }).join('\n\n');

  return `You are a world-class TikTok creative director. Your job is to create a complete, production-ready creative brief for a TikTok ad/video.

## Context

**Niche**: ${opts.niche}
**Product/Service**: ${opts.product}

## Top Performing Content in This Niche

${videoContext}

## Brief Requirements

Create a complete creative brief that:
1. Uses the PROVEN patterns from the top-performing content above
2. Is tailored specifically to promote "${opts.product}"
3. Feels native to TikTok (not like a traditional ad)
4. Includes an A/B testing variant

The brief should be specific enough that a content creator could produce the video with no additional context.

## Format Guidelines

- Hook must grab attention in under 3 seconds
- Total video should be 15-45 seconds (match what's working in this niche)
- Text overlays should be punchy (3-6 words max per screen)
- CTA should feel natural, not salesy
- Hashtags should mix trending + niche + branded (if applicable)`;
}

export const CREATIVE_BRIEF_TOOL = {
  name: 'save_creative_brief',
  description: 'Save the complete creative brief',
  input_schema: {
    type: 'object' as const,
    properties: {
      hook: {
        type: 'object' as const,
        properties: {
          script: { type: 'string' as const, description: 'Exact script for the first 3 seconds' },
          type: {
            type: 'string' as const,
            enum: ['question', 'shock', 'curiosity_gap', 'bold_claim', 'visual', 'story', 'pov', 'unknown'],
          },
          durationSeconds: { type: 'number' as const },
        },
        required: ['script', 'type', 'durationSeconds'],
      },
      body: {
        type: 'array' as const,
        items: {
          type: 'object' as const,
          properties: {
            scene: { type: 'number' as const },
            description: { type: 'string' as const, description: 'What happens in this scene (visual + audio)' },
            durationSeconds: { type: 'number' as const },
            textOverlay: { type: 'string' as const, description: 'Text shown on screen (optional)' },
          },
          required: ['scene', 'description', 'durationSeconds'],
        },
      },
      cta: {
        type: 'object' as const,
        properties: {
          type: {
            type: 'string' as const,
            enum: ['link_in_bio', 'comment_cta', 'direct_url', 'app_download', 'follow_cta', 'soft_sell', 'none'],
          },
          script: { type: 'string' as const },
          placement: { type: 'string' as const, enum: ['beginning', 'middle', 'end'] },
        },
        required: ['type', 'script', 'placement'],
      },
      music: {
        type: 'object' as const,
        properties: {
          recommendation: { type: 'string' as const, description: 'Specific sound or type of music to use' },
          reasoning: { type: 'string' as const },
        },
        required: ['recommendation', 'reasoning'],
      },
      hashtags: {
        type: 'object' as const,
        properties: {
          trending: { type: 'array' as const, items: { type: 'string' as const } },
          niche: { type: 'array' as const, items: { type: 'string' as const } },
          branded: { type: 'array' as const, items: { type: 'string' as const } },
        },
        required: ['trending', 'niche', 'branded'],
      },
      abVariant: {
        type: 'object' as const,
        properties: {
          change: { type: 'string' as const, description: 'What to change for the A/B test' },
          reasoning: { type: 'string' as const },
        },
        required: ['change', 'reasoning'],
      },
      totalDurationSeconds: { type: 'number' as const },
    },
    required: ['hook', 'body', 'cta', 'music', 'hashtags', 'abVariant', 'totalDurationSeconds'],
  },
};

export function buildHooksPrompt(
  videos: TikTokVideo[],
  niche: string,
  count: number
): string {
  const topDescriptions = videos
    .sort((a, b) => b.views - a.views)
    .slice(0, 20)
    .map((v, i) => `${i + 1}. [${formatNumber(v.views)} views] "${v.description.slice(0, 120)}"`)
    .join('\n');

  return `You are a TikTok hook specialist. Generate ${count} unique hook ideas for the "${niche}" niche.

## Top Performing Descriptions in This Niche

${topDescriptions}

## Requirements

Each hook should:
- Grab attention in under 3 seconds
- Be based on patterns from the top-performing content above
- Include the exact script (what to say/show)
- Be diverse — cover different hook types (question, shock, curiosity gap, bold claim, story, pov)
- Feel native to TikTok`;
}

export const HOOKS_TOOL = {
  name: 'save_hooks',
  description: 'Save generated hook ideas',
  input_schema: {
    type: 'object' as const,
    properties: {
      hooks: {
        type: 'array' as const,
        items: {
          type: 'object' as const,
          properties: {
            type: {
              type: 'string' as const,
              enum: ['question', 'shock', 'curiosity_gap', 'bold_claim', 'visual', 'story', 'pov'],
            },
            script: { type: 'string' as const, description: 'Exact words/actions for the hook' },
            reasoning: { type: 'string' as const, description: 'Why this hook should work based on the data' },
          },
          required: ['type', 'script', 'reasoning'],
        },
      },
    },
    required: ['hooks'],
  },
};
