import type { ScrapeOptions, ScrapeResult, TikTokAuthor } from '@tiktok-intel/shared';
import { ScraperProvider } from './base';
import { PlaywrightProvider } from './playwright';
import { EnsembledataProvider } from './ensembledata';

export { ScraperProvider } from './base';
export { PlaywrightProvider } from './playwright';
export { EnsembledataProvider } from './ensembledata';

/**
 * Provider factory with automatic fallback chain.
 * Tries primary provider first, falls back to next in chain on failure.
 */
export class ScraperManager {
  private providers: ScraperProvider[] = [];
  private playwrightInstance: PlaywrightProvider | null = null;

  addProvider(provider: ScraperProvider): void {
    this.providers.push(provider);
    if (provider instanceof PlaywrightProvider) {
      this.playwrightInstance = provider;
    }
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

  /**
   * Clean up browser resources. Call when done scraping.
   */
  async close(): Promise<void> {
    if (this.playwrightInstance) {
      await this.playwrightInstance.close();
    }
  }

  private async withFallback<T>(
    operation: (provider: ScraperProvider) => Promise<T>
  ): Promise<T> {
    if (this.providers.length === 0) {
      throw new Error(
        'No scraper providers configured. This should not happen — Playwright is the default.'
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
 *
 * Default: Playwright (no API key needed) — scrapes TikTok web pages directly.
 * Optional: If TIKTOK_API_KEY is set, adds paid API as primary (faster, more reliable)
 *           with Playwright as fallback.
 */
export function createScraper(config?: {
  tiktokApiKey?: string;
  tiktokApiProvider?: string;
}): ScraperManager {
  const manager = new ScraperManager();

  // If a paid API key is provided, use it as primary (faster, no browser overhead)
  if (config?.tiktokApiKey) {
    const provider = config.tiktokApiProvider || 'ensembledata';
    switch (provider) {
      case 'ensembledata':
        manager.addProvider(new EnsembledataProvider(config.tiktokApiKey));
        break;
      default:
        manager.addProvider(new EnsembledataProvider(config.tiktokApiKey));
    }
  }

  // Always add Playwright as fallback (or primary if no API key)
  manager.addProvider(new PlaywrightProvider());

  return manager;
}
