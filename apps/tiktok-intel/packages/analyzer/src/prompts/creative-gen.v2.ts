import type { TikTokVideo, VideoAnalysis, IntelligenceContext } from '@tiktok-intel/shared';
import { formatNumber } from '@tiktok-intel/shared';

export const CREATIVE_GEN_V2_PROMPT_VERSION = 'creative-gen-v2.0.0';

export function buildIntelligentBriefPrompt(
  videos: TikTokVideo[],
  analyses: Map<string, VideoAnalysis>,
  intelligence: IntelligenceContext,
  opts: { niche: string; product: string }
): string {
  // Build top videos context (same as v1)
  const topVideos = [...videos]
    .sort((a, b) => b.views - a.views)
    .slice(0, 10);

  const videoContext = topVideos.map((v, i) => {
    const analysis = analyses.get(v.id);
    return `${i + 1}. @${v.author.username} — ${formatNumber(v.views)} views, ${formatNumber(v.likes)} likes
   "${v.description.slice(0, 150)}"
   ${analysis ? `Hook: ${analysis.hook.type}, Format: ${analysis.structure.format}, CTA: ${analysis.structure.ctaType}` : ''}`;
  }).join('\n\n');

  // Build intelligence sections
  let formulaSection = '';
  if (intelligence.topFormulas.length > 0) {
    const formulaLines = intelligence.topFormulas.slice(0, 5).map((f, i) =>
      `${i + 1}. ${f.formula} = ${f.engagementMultiplier}x avg engagement (${f.sampleCount} videos, ${Math.round(f.confidence * 100)}% confidence, ${Math.round(f.viralRate * 100)}% viral rate)`
    ).join('\n');

    formulaSection = `
## DATA-BACKED CREATIVE FORMULAS (from statistical analysis)

The following combinations are PROVEN to drive the highest engagement:

${formulaLines}

YOU MUST use one of the top 3 formulas as the base structure for this brief. This is not optional — the data shows these work.`;
  }

  let correlationSection = '';
  if (intelligence.correlations.length > 0) {
    const corrLines = intelligence.correlations.slice(0, 8).map(c => {
      const sign = c.engagementImpact > 0 ? '+' : '';
      return `- ${c.attribute}=${c.value}: ${sign}${(c.engagementImpact * 100).toFixed(0)}% vs avg (${c.sampleCount} samples)`;
    }).join('\n');

    correlationSection = `
## STRONGEST ENGAGEMENT PREDICTORS

${corrLines}`;
  }

  let examplesSection = '';
  if (intelligence.relevantExamples.length > 0) {
    const exampleLines = intelligence.relevantExamples.slice(0, 5).map((ex, i) => {
      const v = ex.video;
      const a = ex.analysis;
      const views = v ? formatNumber(v.views) : '?';
      const author = v?.author?.username || '?';
      const desc = v?.description?.slice(0, 100) || ex.sourceText.slice(0, 100);
      const hookInfo = a ? `Hook: ${a.hook.type}, Format: ${a.structure.format}` : '';
      return `${i + 1}. @${author} — ${Math.round(ex.similarity * 100)}% relevance, ${views} views
   "${desc}"
   ${hookInfo}`;
    }).join('\n\n');

    examplesSection = `
## MOST RELEVANT HIGH-PERFORMING EXAMPLES (from semantic search)

These videos are semantically closest to your product/niche:

${exampleLines}`;
  }

  return `You are a world-class TikTok creative director backed by a data intelligence system. Your briefs are STATISTICALLY GROUNDED — not guessing.

## Context

**Niche**: ${opts.niche}
**Product/Service**: ${opts.product}

## Top Performing Content in This Niche

${videoContext}
${formulaSection}
${correlationSection}
${examplesSection}

## Brief Requirements

Create a complete creative brief that:
1. STRICTLY follows the highest-performing creative formula from the data above
2. Is tailored specifically to promote "${opts.product}"
3. Feels native to TikTok (not like a traditional ad)
4. Includes an A/B testing variant based on the second-best formula
5. References WHY each choice was made based on the data

The brief should be specific enough that a content creator could produce the video with no additional context.

## Format Guidelines

- Hook must grab attention in under 3 seconds
- Total video should match the optimal duration from the formulas
- Text overlays: punchy, 3-6 words max per screen
- CTA should match what the data shows works
- Hashtags: mix trending + niche + branded`;
}
