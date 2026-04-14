import type { TikTokVideo, VideoAnalysis } from '@tiktok-intel/shared';
import { calculateEngagement } from '@tiktok-intel/shared';
import { callWithTool, type ClaudeCallOptions } from '../claude-client';
import {
  buildVideoAnalysisPrompt,
  VIDEO_ANALYSIS_TOOL,
  VIDEO_ANALYSIS_PROMPT_VERSION,
} from '../prompts/video-analysis.v1';

/**
 * Analyze a single TikTok video using Claude.
 * Returns a structured VideoAnalysis object.
 */
export async function analyzeVideo(
  video: TikTokVideo,
  options: ClaudeCallOptions
): Promise<VideoAnalysis> {
  const prompt = buildVideoAnalysisPrompt(video);
  const engagement = calculateEngagement(video);

  const result = await callWithTool<{
    hook: { type: string; text: string; effectiveness: number };
    structure: { format: string; pacing: string; ctaType: string; ctaPlacement: string };
    contentSignals: {
      emotionalTone: string[];
      persuasionTechniques: string[];
      targetDemographic: string;
      productIntegration: string;
    };
  }>(
    'You are an expert TikTok creative strategist. Analyze the video and provide structured output.',
    prompt,
    VIDEO_ANALYSIS_TOOL,
    options
  );

  return {
    videoId: video.id,
    hook: {
      type: result.hook.type as any,
      text: result.hook.text,
      effectiveness: Math.max(1, Math.min(10, result.hook.effectiveness)),
    },
    structure: {
      format: result.structure.format as any,
      pacing: result.structure.pacing as any,
      ctaType: result.structure.ctaType as any,
      ctaPlacement: result.structure.ctaPlacement as any,
    },
    contentSignals: {
      emotionalTone: result.contentSignals.emotionalTone,
      persuasionTechniques: result.contentSignals.persuasionTechniques,
      targetDemographic: result.contentSignals.targetDemographic,
      productIntegration: result.contentSignals.productIntegration as any,
    },
    engagement,
    model: options.model,
    promptVersion: VIDEO_ANALYSIS_PROMPT_VERSION,
    analyzedAt: new Date().toISOString(),
  };
}
