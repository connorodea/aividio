import type { ScrapeOptions, ScrapeResult, TikTokAuthor } from '@tiktok-intel/shared';

/**
 * Abstract scraper provider. All data sources (paid APIs, Playwright, manual)
 * implement this interface. The analysis layer never knows which provider is active.
 */
export abstract class ScraperProvider {
  abstract readonly name: string;

  /** Scrape videos from a specific user's profile */
  abstract scrapeUser(username: string, options: ScrapeOptions): Promise<ScrapeResult>;

  /** Scrape videos by hashtag */
  abstract scrapeHashtag(hashtag: string, options: ScrapeOptions): Promise<ScrapeResult>;

  /** Scrape trending videos */
  abstract scrapeTrending(options: ScrapeOptions): Promise<ScrapeResult>;

  /** Get user profile info */
  abstract getUserInfo(username: string): Promise<TikTokAuthor | null>;

  /** Health check — can this provider currently serve requests? */
  abstract isAvailable(): Promise<boolean>;
}
