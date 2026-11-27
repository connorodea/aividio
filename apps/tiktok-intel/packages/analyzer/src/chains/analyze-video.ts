import type { TikTokVideo, VideoAnalysis } from '@tiktok-intel/shared';
import { calculateEngagement } from '@tiktok-intel/shared';
import { callWithTool, type AICallOptions } from '../openai-client';
import {
  buildVideoAnalysisPromptV11,
  VIDEO_ANALYSIS_V11_TOOL,
  VIDEO_ANALYSIS_V11_PROMPT_VERSION,
} from '../prompts/video-analysis.v1.1';

/**
 * Analyze a single TikTok video using OpenAI (v1.1 prompt).
 * Now includes ad signals, virality factors, and replicability scoring.
 */
export async function analyzeVideo(
  video: TikTokVideo,
  options: AICallOptions
): Promise<VideoAnalysis> {
  const prompt = buildVideoAnalysisPromptV11(video);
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
    adSignals: {
      isLikelyAd: boolean;
      adIndicators: string[];
      adFormat: string;
    };
    viralityFactors: {
      primaryDriver: string;
      replicabilityScore: number;
      keyTakeaway: string;
    };
  }>(
    'You are an elite TikTok ad creative analyst. Reverse-engineer this video for ad intelligence.',
    prompt,
    VIDEO_ANALYSIS_V11_TOOL,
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
    adSignals: {
      isLikelyAd: result.adSignals.isLikelyAd,
      adIndicators: result.adSignals.adIndicators,
      adFormat: result.adSignals.adFormat as any,
    },
    viralityFactors: {
      primaryDriver: result.viralityFactors.primaryDriver,
      replicabilityScore: Math.max(1, Math.min(10, result.viralityFactors.replicabilityScore)),
      keyTakeaway: result.viralityFactors.keyTakeaway,
    },
    engagement,
    model: options.model,
    promptVersion: VIDEO_ANALYSIS_V11_PROMPT_VERSION,
    analyzedAt: new Date().toISOString(),
  };
}
