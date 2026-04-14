import type { TikTokVideo, VideoAnalysis, ScoringResult, ScoringDimensions } from '@tiktok-intel/shared';
import { calculateEngagement } from '@tiktok-intel/shared';
import { extractDimensions, buildMusicCounts } from './dimensions';

export interface PatternScorerOptions {
  minSampleSize?: number;
}

export function computeScoringMatrix(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>,
  options?: PatternScorerOptions
): ScoringResult[] {
  const minSamples = options?.minSampleSize ?? 2;
  const musicCounts = buildMusicCounts(videos);

  // Group videos by their dimension combination
  const groups = new Map<string, {
    dimensions: ScoringDimensions;
    views: number[];
    likesPerView: number[];
    sharesPerView: number[];
    commentsPerView: number[];
    engagementScores: number[];
    viralCount: number;
    strongCount: number;
  }>();

  for (const video of videos) {
    const analysis = analyses.get(video.id);
    if (!analysis) continue;

    const dims = extractDimensions(video, analysis, musicCounts);
    const engagement = calculateEngagement(video);

    const key = [
      dims.hookType || '_',
      dims.contentFormat || '_',
      dims.durationBucket || '_',
      dims.musicType || '_',
      dims.pacing || '_',
      dims.ctaType || '_',
    ].join('|');

    if (!groups.has(key)) {
      groups.set(key, {
        dimensions: dims,
        views: [],
        likesPerView: [],
        sharesPerView: [],
        commentsPerView: [],
        engagementScores: [],
        viralCount: 0,
        strongCount: 0,
      });
    }

    const group = groups.get(key)!;
    group.views.push(video.views);
    group.likesPerView.push(engagement.likesPerView);
    group.sharesPerView.push(engagement.sharesPerView);
    group.commentsPerView.push(engagement.commentsPerView);

    // Composite engagement score (same weighting as engagement.ts)
    const compositeScore = engagement.sharesPerView * 0.4 + engagement.likesPerView * 0.35 + engagement.commentsPerView * 0.25;
    group.engagementScores.push(compositeScore);

    if (engagement.tier === 'viral') group.viralCount++;
    if (engagement.tier === 'strong') group.strongCount++;
  }

  // Convert groups to results
  const results: ScoringResult[] = [];

  for (const [, group] of groups) {
    if (group.views.length < minSamples) continue;

    const n = group.views.length;
    results.push({
      dimensions: group.dimensions,
      sampleCount: n,
      avgViews: avg(group.views),
      avgLikesPerView: avg(group.likesPerView),
      avgSharesPerView: avg(group.sharesPerView),
      avgCommentsPerView: avg(group.commentsPerView),
      viralCount: group.viralCount,
      strongCount: group.strongCount,
      avgEngagementScore: avg(group.engagementScores),
      confidence: Math.min(0.99, 1 - 1 / Math.sqrt(n)),
    });
  }

  return results.sort((a, b) => b.avgEngagementScore * b.confidence - a.avgEngagementScore * a.confidence);
}

function avg(arr: number[]): number {
  if (arr.length === 0) return 0;
  return arr.reduce((sum, v) => sum + v, 0) / arr.length;
}
