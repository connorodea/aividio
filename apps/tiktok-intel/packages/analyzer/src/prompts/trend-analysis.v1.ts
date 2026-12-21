import type { TikTokVideo, VideoAnalysis } from '@tiktok-intel/shared';
import { formatNumber, calculateEngagement } from '@tiktok-intel/shared';

export const TREND_ANALYSIS_PROMPT_VERSION = 'trend-analysis-v1.0.0';

export function buildTrendAnalysisPrompt(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>,
  niche: string
): string {
  // Summarize video data
  const totalViews = videos.reduce((sum, v) => sum + v.views, 0);
  const avgViews = Math.round(totalViews / videos.length);
  const avgDuration = Math.round(
    videos.reduce((sum, v) => sum + v.durationSeconds, 0) / videos.length
  );

  // Aggregate hashtags
  const hashtagCounts = new Map<string, number>();
  for (const v of videos) {
    for (const h of v.hashtags) {
      hashtagCounts.set(h, (hashtagCounts.get(h) || 0) + 1);
    }
  }
  const topHashtags = [...hashtagCounts.entries()]
    .sort((a, b) => b[1] - a[1])
    .slice(0, 15);

  // Aggregate music
  const musicCounts = new Map<string, { title: string; author: string; count: number }>();
  for (const v of videos) {
    const key = v.music.id || v.music.title;
    if (!key) continue;
    const existing = musicCounts.get(key);
    if (existing) {
      existing.count++;
    } else {
      musicCounts.set(key, { title: v.music.title, author: v.music.author, count: 1 });
    }
  }
  const topMusic = [...musicCounts.values()]
    .sort((a, b) => b.count - a.count)
    .slice(0, 10);

  // Build analysis summaries if available
  let analysisSection = '';
  if (analyses.size > 0) {
    const hookCounts = new Map<string, number>();
    const formatCounts = new Map<string, number>();
    const ctaCounts = new Map<string, number>();

    for (const [, a] of analyses) {
      hookCounts.set(a.hook.type, (hookCounts.get(a.hook.type) || 0) + 1);
      formatCounts.set(a.structure.format, (formatCounts.get(a.structure.format) || 0) + 1);
      ctaCounts.set(a.structure.ctaType, (ctaCounts.get(a.structure.ctaType) || 0) + 1);
    }

    analysisSection = `
## Per-Video Analysis Summary (${analyses.size} videos analyzed)

**Hook Types**: ${[...hookCounts.entries()].map(([k, v]) => `${k}(${v})`).join(', ')}
**Content Formats**: ${[...formatCounts.entries()].map(([k, v]) => `${k}(${v})`).join(', ')}
**CTA Types**: ${[...ctaCounts.entries()].map(([k, v]) => `${k}(${v})`).join(', ')}`;
  }

  // Build per-video list (top 20 by views)
  const topVideos = [...videos]
    .sort((a, b) => b.views - a.views)
    .slice(0, 20);

  const videoList = topVideos.map((v, i) => {
    const eng = calculateEngagement(v);
    const analysis = analyses.get(v.id);
    return `${i + 1}. [${formatNumber(v.views)} views, ${eng.tier}] @${v.author.username}: "${v.description.slice(0, 100)}" (${v.durationSeconds}s)${
      analysis ? ` — Hook: ${analysis.hook.type}, Format: ${analysis.structure.format}` : ''
    }`;
  }).join('\n');

  return `You are a TikTok trend analyst specializing in identifying winning creative patterns for paid and organic content.

## Task
Analyze ${videos.length} TikTok videos from the "${niche}" niche to identify actionable trends, patterns, and content gaps.

## Aggregate Data

- **Total videos**: ${videos.length}
- **Total views**: ${formatNumber(totalViews)}
- **Average views**: ${formatNumber(avgViews)}
- **Average duration**: ${avgDuration}s

**Top Hashtags**: ${topHashtags.map(([h, c]) => `#${h}(${c})`).join(', ')}

**Top Music**: ${topMusic.map(m => `"${m.title}" by ${m.author} (${m.count} uses)`).join(', ')}
${analysisSection}

## Top Videos by Views

${videoList}

## Analysis Guidelines

1. **Dominant Formats**: What content structures appear most often in high-performing videos? Give percentages.
2. **Hook Patterns**: Which hook types correlate with the best engagement? Cross-reference hook type with engagement tier.
3. **Music Trends**: Are specific sounds trending? Estimate velocity: rising (growing fast), peaking (widely used), or declining.
4. **Content Gaps**: What angles, formats, or perspectives are MISSING? These represent opportunities.
5. **Saturation Signal**: Based on posting volume and engagement trends, is this niche rising, peaking, declining, or saturated?
6. **Key Insight**: What is the single most actionable insight from this data?`;
}

export const TREND_ANALYSIS_TOOL = {
  name: 'save_trend_analysis',
  description: 'Save the structured trend analysis for a niche',
  input_schema: {
    type: 'object' as const,
    properties: {
      dominantFormats: {
        type: 'array' as const,
        items: {
          type: 'object' as const,
          properties: {
            format: { type: 'string' as const },
            percentage: { type: 'number' as const, description: 'Percentage of videos using this format (0-100)' },
          },
          required: ['format', 'percentage'],
        },
      },
      topHookPatterns: {
        type: 'array' as const,
        items: {
          type: 'object' as const,
          properties: {
            type: { type: 'string' as const },
            avgEngagement: { type: 'number' as const, description: 'Average engagement rate (0-1)' },
            count: { type: 'number' as const },
          },
          required: ['type', 'avgEngagement', 'count'],
        },
      },
      musicTrends: {
        type: 'array' as const,
        items: {
          type: 'object' as const,
          properties: {
            title: { type: 'string' as const },
            author: { type: 'string' as const },
            useCount: { type: 'number' as const },
            velocity: { type: 'string' as const, enum: ['rising', 'peaking', 'declining'] },
          },
          required: ['title', 'author', 'useCount', 'velocity'],
        },
      },
      contentGaps: {
        type: 'array' as const,
        items: { type: 'string' as const },
        description: 'Missing content angles that represent opportunities',
      },
      saturationSignal: {
        type: 'string' as const,
        enum: ['rising', 'peaking', 'declining', 'saturated'],
      },
    },
    required: ['dominantFormats', 'topHookPatterns', 'musicTrends', 'contentGaps', 'saturationSignal'],
  },
};
