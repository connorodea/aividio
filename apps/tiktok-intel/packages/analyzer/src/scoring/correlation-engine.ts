import type { TikTokVideo, VideoAnalysis, CorrelationResult } from '@tiktok-intel/shared';
import { calculateEngagement } from '@tiktok-intel/shared';
import { extractDimensions, buildMusicCounts } from './dimensions';

export function computeCorrelations(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>
): CorrelationResult[] {
  const musicCounts = buildMusicCounts(videos);

  // Build scored dataset
  const scored: Array<{
    dims: Record<string, string>;
    engagementScore: number;
    isViral: boolean;
  }> = [];

  for (const video of videos) {
    const analysis = analyses.get(video.id);
    if (!analysis) continue;

    const dims = extractDimensions(video, analysis, musicCounts);
    const engagement = calculateEngagement(video);
    const compositeScore = engagement.sharesPerView * 0.4 + engagement.likesPerView * 0.35 + engagement.commentsPerView * 0.25;

    scored.push({
      dims: {
        hook_type: dims.hookType || 'unknown',
        content_format: dims.contentFormat || 'other',
        duration_bucket: dims.durationBucket || '15-25',
        music_type: dims.musicType || 'other',
        pacing: dims.pacing || 'medium',
        cta_type: dims.ctaType || 'none',
      },
      engagementScore: compositeScore,
      isViral: engagement.tier === 'viral',
    });
  }

  if (scored.length === 0) return [];

  // Global average
  const globalAvg = scored.reduce((sum, s) => sum + s.engagementScore, 0) / scored.length;

  // Per-attribute analysis
  const results: CorrelationResult[] = [];
  const dimensions = ['hook_type', 'content_format', 'duration_bucket', 'music_type', 'pacing', 'cta_type'];

  for (const dim of dimensions) {
    // Group by value
    const groups = new Map<string, { scores: number[]; viralCount: number }>();

    for (const item of scored) {
      const val = item.dims[dim];
      if (!groups.has(val)) {
        groups.set(val, { scores: [], viralCount: 0 });
      }
      const g = groups.get(val)!;
      g.scores.push(item.engagementScore);
      if (item.isViral) g.viralCount++;
    }

    for (const [value, group] of groups) {
      if (group.scores.length < 2) continue;

      const valueAvg = group.scores.reduce((s, v) => s + v, 0) / group.scores.length;
      const impact = globalAvg > 0 ? (valueAvg - globalAvg) / globalAvg : 0;

      results.push({
        attribute: dim,
        value,
        engagementImpact: impact,
        viralRate: group.viralCount / group.scores.length,
        sampleCount: group.scores.length,
        confidence: Math.min(0.99, 1 - 1 / Math.sqrt(group.scores.length)),
      });
    }
  }

  return results.sort((a, b) => Math.abs(b.engagementImpact) - Math.abs(a.engagementImpact));
}
