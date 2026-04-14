import type { TikTokVideo, VideoAnalysis, TrendAnalysis } from '@tiktok-intel/shared';
import { callWithTool, type ClaudeCallOptions } from '../claude-client';
import {
  buildTrendAnalysisPrompt,
  TREND_ANALYSIS_TOOL,
  TREND_ANALYSIS_PROMPT_VERSION,
} from '../prompts/trend-analysis.v1';

export interface TrendAnalysisOptions extends ClaudeCallOptions {
  niche: string;
}

/**
 * Analyze trends across a collection of videos for a niche.
 */
export async function analyzeTrend(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>,
  options: TrendAnalysisOptions
): Promise<TrendAnalysis> {
  const prompt = buildTrendAnalysisPrompt(videos, analyses, options.niche);

  const result = await callWithTool<{
    dominantFormats: Array<{ format: string; percentage: number }>;
    topHookPatterns: Array<{ type: string; avgEngagement: number; count: number }>;
    musicTrends: Array<{ title: string; author: string; useCount: number; velocity: string }>;
    contentGaps: string[];
    saturationSignal: string;
  }>(
    'You are an expert TikTok trend analyst. Analyze the niche data and provide structured insights.',
    prompt,
    TREND_ANALYSIS_TOOL,
    options
  );

  // Calculate date range from videos
  const timestamps = videos.map((v) => v.createdAt).filter((t) => t > 0);
  const minTime = Math.min(...timestamps);
  const maxTime = Math.max(...timestamps);

  return {
    niche: options.niche,
    videoCount: videos.length,
    dateRange: {
      from: minTime > 0 ? new Date(minTime * 1000).toISOString().split('T')[0] : 'unknown',
      to: maxTime > 0 ? new Date(maxTime * 1000).toISOString().split('T')[0] : 'unknown',
    },
    dominantFormats: result.dominantFormats.map((f) => ({
      format: f.format as any,
      percentage: f.percentage,
    })),
    topHookPatterns: result.topHookPatterns.map((h) => ({
      type: h.type as any,
      avgEngagement: h.avgEngagement,
      count: h.count,
    })),
    musicTrends: result.musicTrends.map((m) => ({
      title: m.title,
      author: m.author,
      useCount: m.useCount,
      velocity: m.velocity as any,
    })),
    contentGaps: result.contentGaps,
    saturationSignal: result.saturationSignal as any,
    model: options.model,
    promptVersion: TREND_ANALYSIS_PROMPT_VERSION,
    analyzedAt: new Date().toISOString(),
  };
}
