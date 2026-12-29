import type { EngagementMetrics, EngagementTier, TikTokVideo } from '../types';

/**
 * Thresholds based on empirical TikTok engagement data.
 * Likes/views > 4% = strong, shares/views > 1% = viral signal,
 * comments/views > 0.5% = high discussion.
 */
const THRESHOLDS = {
  likes: { viral: 0.08, strong: 0.04, average: 0.015 },
  shares: { viral: 0.02, strong: 0.01, average: 0.003 },
  comments: { viral: 0.01, strong: 0.005, average: 0.001 },
};

export function calculateEngagement(video: TikTokVideo): EngagementMetrics {
  const { views, likes, shares, comments } = video;

  if (views === 0) {
    return {
      likesPerView: 0,
      sharesPerView: 0,
      commentsPerView: 0,
      tier: 'underperforming',
    };
  }

  const likesPerView = likes / views;
  const sharesPerView = shares / views;
  const commentsPerView = comments / views;

  const tier = classifyTier(likesPerView, sharesPerView, commentsPerView);

  return { likesPerView, sharesPerView, commentsPerView, tier };
}

function classifyTier(
  likesPerView: number,
  sharesPerView: number,
  commentsPerView: number
): EngagementTier {
  // Score each metric 0-3
  const likeScore = scoreMetric(likesPerView, THRESHOLDS.likes);
  const shareScore = scoreMetric(sharesPerView, THRESHOLDS.shares);
  const commentScore = scoreMetric(commentsPerView, THRESHOLDS.comments);

  // Weighted average: shares weigh most (virality signal), then likes, then comments
  const weighted = shareScore * 0.4 + likeScore * 0.35 + commentScore * 0.25;

  if (weighted >= 2.5) return 'viral';
  if (weighted >= 1.5) return 'strong';
  if (weighted >= 0.5) return 'average';
  return 'underperforming';
}

function scoreMetric(
  value: number,
  thresholds: { viral: number; strong: number; average: number }
): number {
  if (value >= thresholds.viral) return 3;
  if (value >= thresholds.strong) return 2;
  if (value >= thresholds.average) return 1;
  return 0;
}

export function formatNumber(n: number): string {
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(1)}B`;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toString();
}

export function formatPercentage(ratio: number): string {
  return `${(ratio * 100).toFixed(2)}%`;
}

export function relativeTime(unixTimestamp: number): string {
  const now = Date.now() / 1000;
  const diff = now - unixTimestamp;

  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  if (diff < 604800) return `${Math.floor(diff / 86400)}d ago`;
  if (diff < 2592000) return `${Math.floor(diff / 604800)}w ago`;
  return `${Math.floor(diff / 2592000)}mo ago`;
}

export function sortVideos(
  videos: TikTokVideo[],
  by: 'views' | 'likes' | 'shares' | 'recent' | 'engagement' = 'views'
): TikTokVideo[] {
  const sorted = [...videos];

  switch (by) {
    case 'views':
      return sorted.sort((a, b) => b.views - a.views);
    case 'likes':
      return sorted.sort((a, b) => b.likes - a.likes);
    case 'shares':
      return sorted.sort((a, b) => b.shares - a.shares);
    case 'recent':
      return sorted.sort((a, b) => b.createdAt - a.createdAt);
    case 'engagement': {
      return sorted.sort((a, b) => {
        const aEng = calculateEngagement(a);
        const bEng = calculateEngagement(b);
        const aScore = aEng.likesPerView * 0.35 + aEng.sharesPerView * 0.4 + aEng.commentsPerView * 0.25;
        const bScore = bEng.likesPerView * 0.35 + bEng.sharesPerView * 0.4 + bEng.commentsPerView * 0.25;
        return bScore - aScore;
      });
    }
  }
}
