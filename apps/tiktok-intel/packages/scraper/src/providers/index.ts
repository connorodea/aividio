import type { ScrapeOptions, ScrapeResult, TikTokAuthor } from '@tiktok-intel/shared';
import { ScraperProvider } from './base';
import { EnsembledataProvider } from './ensembledata';

export { ScraperProvider } from './base';
export { EnsembledataProvider } from './ensembledata';

/**
 * Provider factory with automatic fallback chain.
 * Tries primary provider first, falls back to next in chain on failure.
 */
export class ScraperManager {
  private providers: ScraperProvider[] = [];

  addProvider(provider: ScraperProvider): void {
    this.providers.push(provider);
  }

  get activeProviders(): string[] {
    return this.providers.map((p) => p.name);
  }

  async scrapeUser(username: string, options: ScrapeOptions): Promise<ScrapeResult> {
    return this.withFallback((provider) => provider.scrapeUser(username, options));
  }

  async scrapeHashtag(hashtag: string, options: ScrapeOptions): Promise<ScrapeResult> {
    return this.withFallback((provider) => provider.scrapeHashtag(hashtag, options));
  }

  async scrapeTrending(options: ScrapeOptions): Promise<ScrapeResult> {
    return this.withFallback((provider) => provider.scrapeTrending(options));
  }

  async getUserInfo(username: string): Promise<TikTokAuthor | null> {
    return this.withFallback((provider) => provider.getUserInfo(username));
  }

  private async withFallback<T>(
    operation: (provider: ScraperProvider) => Promise<T>
  ): Promise<T> {
    if (this.providers.length === 0) {
      throw new Error(
        'No scraper providers configured. Set TIKTOK_API_KEY in .env or run `tiktok-intel config`.'
      );
    }

    const errors: Array<{ provider: string; error: Error }> = [];

    for (const provider of this.providers) {
      try {
        return await operation(provider);
      } catch (err) {
        const error = err instanceof Error ? err : new Error(String(err));
        errors.push({ provider: provider.name, error });
        // Continue to next provider
      }
    }

    const summary = errors
      .map((e) => `  ${e.provider}: ${e.error.message}`)
      .join('\n');
    throw new Error(`All scraper providers failed:\n${summary}`);
  }
}

/**
 * Create a ScraperManager from environment config.
 */
export function createScraper(config: {
  tiktokApiKey?: string;
  tiktokApiProvider?: string;
}): ScraperManager {
  const manager = new ScraperManager();

  if (config.tiktokApiKey) {
    const provider = config.tiktokApiProvider || 'ensembledata';

    switch (provider) {
      case 'ensembledata':
        manager.addProvider(new EnsembledataProvider(config.tiktokApiKey));
        break;
      // Future: case 'tikhub': ...
      default:
        manager.addProvider(new EnsembledataProvider(config.tiktokApiKey));
    }
  }

  // Future: add Playwright fallback if no API key or as secondary

  return manager;
}
