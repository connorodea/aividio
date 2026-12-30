import type { TikTokVideo, VideoAnalysis, CreativeBrief, IntelligenceContext } from '@tiktok-intel/shared';
import { callWithTool, type AICallOptions } from '../openai-client';
import {
  buildCreativeBriefPrompt,
  CREATIVE_BRIEF_TOOL,
  CREATIVE_GEN_PROMPT_VERSION,
  buildHooksPrompt,
  HOOKS_TOOL,
} from '../prompts/creative-gen.v1';

export interface GenerateBriefOptions extends AICallOptions {
  niche: string;
  product: string;
}

/**
 * Generate a complete creative brief from video data and analyses.
 */
export async function generateBrief(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>,
  options: GenerateBriefOptions
): Promise<CreativeBrief> {
  const prompt = buildCreativeBriefPrompt(videos, analyses, {
    niche: options.niche,
    product: options.product,
  });

  const result = await callWithTool<{
    hook: { script: string; type: string; durationSeconds: number };
    body: Array<{ scene: number; description: string; durationSeconds: number; textOverlay?: string }>;
    cta: { type: string; script: string; placement: string };
    music: { recommendation: string; reasoning: string };
    hashtags: { trending: string[]; niche: string[]; branded: string[] };
    abVariant: { change: string; reasoning: string };
    totalDurationSeconds: number;
  }>(
    'You are a world-class TikTok creative director. Create a complete, production-ready creative brief.',
    prompt,
    CREATIVE_BRIEF_TOOL,
    options
  );

  return {
    niche: options.niche,
    product: options.product,
    sourceVideoIds: videos.map((v) => v.id),
    hook: {
      script: result.hook.script,
      type: result.hook.type as any,
      durationSeconds: result.hook.durationSeconds,
    },
    body: result.body,
    cta: {
      type: result.cta.type as any,
      script: result.cta.script,
      placement: result.cta.placement as any,
    },
    music: result.music,
    hashtags: result.hashtags,
    abVariant: result.abVariant,
    totalDurationSeconds: result.totalDurationSeconds,
    model: options.model,
    promptVersion: CREATIVE_GEN_PROMPT_VERSION,
    createdAt: new Date().toISOString(),
  };
}

export interface GenerateIntelligentBriefOptions extends GenerateBriefOptions {
  intelligence: IntelligenceContext;
}

/**
 * Generate a creative brief informed by statistical scoring + semantic search.
 */
export async function generateIntelligentBrief(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>,
  options: GenerateIntelligentBriefOptions
): Promise<CreativeBrief> {
  const { buildIntelligentBriefPrompt, CREATIVE_GEN_V2_PROMPT_VERSION } = await import('../prompts/creative-gen.v2');

  const prompt = buildIntelligentBriefPrompt(videos, analyses, options.intelligence, {
    niche: options.niche,
    product: options.product,
  });

  const result = await callWithTool<{
    hook: { script: string; type: string; durationSeconds: number };
    body: Array<{ scene: number; description: string; durationSeconds: number; textOverlay?: string }>;
    cta: { type: string; script: string; placement: string };
    music: { recommendation: string; reasoning: string };
    hashtags: { trending: string[]; niche: string[]; branded: string[] };
    abVariant: { change: string; reasoning: string };
    totalDurationSeconds: number;
  }>(
    'You are a world-class TikTok creative director backed by a data intelligence system. Create a statistically-grounded creative brief.',
    prompt,
    CREATIVE_BRIEF_TOOL,
    options
  );

  return {
    niche: options.niche,
    product: options.product,
    sourceVideoIds: videos.map((v) => v.id),
    hook: { script: result.hook.script, type: result.hook.type as any, durationSeconds: result.hook.durationSeconds },
    body: result.body,
    cta: { type: result.cta.type as any, script: result.cta.script, placement: result.cta.placement as any },
    music: result.music,
    hashtags: result.hashtags,
    abVariant: result.abVariant,
    totalDurationSeconds: result.totalDurationSeconds,
    model: options.model,
    promptVersion: CREATIVE_GEN_V2_PROMPT_VERSION,
    createdAt: new Date().toISOString(),
  };
}

export interface GenerateHooksOptions extends AICallOptions {
  niche: string;
  count: number;
}

/**
 * Generate hook variations for a niche.
 */
export async function generateHooks(
  videos: TikTokVideo[],
  options: GenerateHooksOptions
): Promise<Array<{ type: string; script: string; reasoning: string }>> {
  const prompt = buildHooksPrompt(videos, options.niche, options.count);

  const result = await callWithTool<{
    hooks: Array<{ type: string; script: string; reasoning: string }>;
  }>(
    'You are a TikTok hook specialist. Generate unique, data-driven hook ideas.',
    prompt,
    HOOKS_TOOL,
    options
  );

  return result.hooks;
}
