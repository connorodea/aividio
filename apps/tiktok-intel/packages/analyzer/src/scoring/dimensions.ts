import type { TikTokVideo, VideoAnalysis, DurationBucket, MusicType, ScoringDimensions } from '@tiktok-intel/shared';

export function getDurationBucket(seconds: number): DurationBucket {
  if (seconds <= 10) return '0-10';
  if (seconds <= 15) return '10-15';
  if (seconds <= 25) return '15-25';
  if (seconds <= 45) return '25-45';
  if (seconds <= 60) return '45-60';
  return '60+';
}

export function getMusicType(
  video: TikTokVideo,
  musicCounts: Map<string, number>,
  trendingThreshold = 3
): MusicType {
  if (video.music.isOriginal) return 'original';
  const key = video.music.id || video.music.title;
  if (!key) return 'other';
  const count = musicCounts.get(key) || 0;
  return count >= trendingThreshold ? 'trending' : 'other';
}

export function buildMusicCounts(videos: TikTokVideo[]): Map<string, number> {
  const counts = new Map<string, number>();
  for (const v of videos) {
    const key = v.music.id || v.music.title;
    if (key) counts.set(key, (counts.get(key) || 0) + 1);
  }
  return counts;
}

export function extractDimensions(
  video: TikTokVideo,
  analysis: VideoAnalysis,
  musicCounts: Map<string, number>
): ScoringDimensions {
  return {
    hookType: analysis.hook.type,
    contentFormat: analysis.structure.format,
    durationBucket: getDurationBucket(video.durationSeconds),
    musicType: getMusicType(video, musicCounts),
    pacing: analysis.structure.pacing,
    ctaType: analysis.structure.ctaType,
  };
}
