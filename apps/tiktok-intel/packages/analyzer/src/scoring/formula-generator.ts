import type { ScoringResult, CreativeFormula } from '@tiktok-intel/shared';

export function generateFormulas(
  scoringResults: ScoringResult[],
  globalAvgEngagement: number,
  options?: { minConfidence?: number; topN?: number }
): CreativeFormula[] {
  const minConf = options?.minConfidence ?? 0.3;
  const topN = options?.topN ?? 20;

  if (globalAvgEngagement === 0) return [];

  const formulas: CreativeFormula[] = [];

  for (const result of scoringResults) {
    if (result.confidence < minConf) continue;

    const d = result.dimensions;
    const parts = [
      d.hookType || '?',
      d.contentFormat || '?',
      d.durationBucket || '?',
      d.musicType || '?',
    ];
    const formula = parts.join(' + ');
    const multiplier = result.avgEngagementScore / globalAvgEngagement;
    const viralRate = result.sampleCount > 0 ? result.viralCount / result.sampleCount : 0;

    formulas.push({
      formula,
      hookType: d.hookType || 'unknown' as any,
      contentFormat: d.contentFormat || 'other' as any,
      durationBucket: d.durationBucket || '15-25' as any,
      musicType: d.musicType || 'other' as any,
      pacing: d.pacing,
      ctaType: d.ctaType,
      engagementMultiplier: Math.round(multiplier * 100) / 100,
      sampleCount: result.sampleCount,
      confidence: result.confidence,
      viralRate: Math.round(viralRate * 100) / 100,
      computedAt: new Date().toISOString(),
    });
  }

  return formulas
    .sort((a, b) => b.engagementMultiplier - a.engagementMultiplier)
    .slice(0, topN);
}
