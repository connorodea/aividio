import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import type {
  ScrapeOptions,
  ScrapeResult,
  TikTokAuthor,
  TikTokVideo,
  TikTokMusic,
} from '@tiktok-intel/shared';
import { ScraperProvider } from './base';

const USER_AGENTS = [
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15',
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:134.0) Gecko/20100101 Firefox/134.0',
];

/**
 * Playwright-based TikTok scraper. No API key required.
 * Loads TikTok web pages and extracts embedded JSON data from
 * __UNIVERSAL_DATA_FOR_REHYDRATION__, __NEXT_DATA__, or SIGI_STATE script tags.
 * Also intercepts API responses during scroll for pagination.
 */
export class PlaywrightProvider extends ScraperProvider {
  readonly name = 'playwright';
  private browser: Browser | null = null;
  private context: BrowserContext | null = null;

  async scrapeUser(username: string, options: ScrapeOptions): Promise<ScrapeResult> {
    const cleanUser = username.replace(/^@/, '');
    const url = `https://www.tiktok.com/@${cleanUser}`;
    const page = await this.getPage();

    try {
      const videos = await this.scrapePageWithScroll(page, url, options.limit, 'user');
      return { videos, hasMore: false, source: 'playwright' };
    } finally {
      await page.close();
    }
  }

  async scrapeHashtag(hashtag: string, options: ScrapeOptions): Promise<ScrapeResult> {
    const cleanTag = hashtag.replace(/^#/, '');
    const url = `https://www.tiktok.com/tag/${cleanTag}`;
    const page = await this.getPage();

    try {
      const videos = await this.scrapePageWithScroll(page, url, options.limit, 'hashtag');
      return { videos, hasMore: false, source: 'playwright' };
    } finally {
      await page.close();
    }
  }

  async scrapeTrending(options: ScrapeOptions): Promise<ScrapeResult> {
    const url = 'https://www.tiktok.com/explore';
    const page = await this.getPage();

    try {
      const videos = await this.scrapePageWithScroll(page, url, options.limit, 'trending');
      return { videos, hasMore: false, source: 'playwright' };
    } finally {
      await page.close();
    }
  }

  async getUserInfo(username: string): Promise<TikTokAuthor | null> {
    const cleanUser = username.replace(/^@/, '');
    const url = `https://www.tiktok.com/@${cleanUser}`;
    const page = await this.getPage();

    try {
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
      await this.randomDelay(1000, 2500);

      const data = await this.extractPageData(page);
      if (!data) return null;

      return this.extractUserInfo(data, cleanUser);
    } catch {
      return null;
    } finally {
      await page.close();
    }
  }

  async isAvailable(): Promise<boolean> {
    try {
      await this.ensureBrowser();
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Clean up browser resources. Call when done scraping.
   */
  async close(): Promise<void> {
    if (this.context) {
      await this.context.close();
      this.context = null;
    }
    if (this.browser) {
      await this.browser.close();
      this.browser = null;
    }
  }

  // ── Core scraping logic ──

  private async scrapePageWithScroll(
    page: Page,
    url: string,
    limit: number,
    type: 'user' | 'hashtag' | 'trending'
  ): Promise<TikTokVideo[]> {
    const allVideos: TikTokVideo[] = [];
    const seenIds = new Set<string>();

    // Intercept API responses for additional data during scrolling
    const interceptedData: any[] = [];
    page.on('response', async (response) => {
      const reqUrl = response.url();
      if (
        reqUrl.includes('/api/post/item_list') ||
        reqUrl.includes('/api/challenge/item_list') ||
        reqUrl.includes('/api/recommend/item_list') ||
        reqUrl.includes('/api/search') ||
        reqUrl.includes('/api/comment/list')
      ) {
        try {
          const json = await response.json();
          if (json?.itemList || json?.items || json?.data) {
            interceptedData.push(json);
          }
        } catch {
          // Not JSON or failed to parse
        }
      }
    });

    // Navigate to the page
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 });
    await this.randomDelay(2000, 4000);

    // Try to dismiss any modals/cookie banners
    await this.dismissModals(page);

    // Extract initial page data from embedded JSON
    const initialData = await this.extractPageData(page);
    if (initialData) {
      const videos = this.extractVideosFromData(initialData, type);
      for (const v of videos) {
        if (!seenIds.has(v.id)) {
          seenIds.add(v.id);
          allVideos.push(v);
        }
      }
    }

    // Scroll to load more videos if we need more
    let scrollAttempts = 0;
    const maxScrollAttempts = Math.ceil(limit / 10);

    while (allVideos.length < limit && scrollAttempts < maxScrollAttempts) {
      // Scroll down
      await page.evaluate(() => {
        window.scrollBy(0, window.innerHeight * 2);
      });
      await this.randomDelay(1500, 3000);

      // Process intercepted API responses
      while (interceptedData.length > 0) {
        const data = interceptedData.shift();
        const items = data?.itemList || data?.items || data?.data?.items || [];
        for (const item of items) {
          const video = this.normalizeVideoItem(item);
          if (video && !seenIds.has(video.id)) {
            seenIds.add(video.id);
            allVideos.push(video);
          }
        }
      }

      // Also try extracting from DOM (some videos render without API calls)
      const domVideos = await this.extractVideosFromDOM(page);
      for (const v of domVideos) {
        if (!seenIds.has(v.id)) {
          seenIds.add(v.id);
          allVideos.push(v);
        }
      }

      scrollAttempts++;
    }

    return allVideos.slice(0, limit);
  }

  // ── Data extraction methods ──

  /**
   * Extract embedded JSON data from TikTok page.
   * Tries multiple known script tag patterns.
   */
  private async extractPageData(page: Page): Promise<any | null> {
    return page.evaluate(() => {
      // Pattern 1: __UNIVERSAL_DATA_FOR_REHYDRATION__ (current TikTok 2025+)
      const universalScript = document.getElementById('__UNIVERSAL_DATA_FOR_REHYDRATION__');
      if (universalScript?.textContent) {
        try {
          return JSON.parse(universalScript.textContent);
        } catch {}
      }

      // Pattern 2: __NEXT_DATA__ (Next.js pages)
      const nextScript = document.getElementById('__NEXT_DATA__');
      if (nextScript?.textContent) {
        try {
          return JSON.parse(nextScript.textContent);
        } catch {}
      }

      // Pattern 3: SIGI_STATE
      const sigiScript = document.getElementById('SIGI_STATE');
      if (sigiScript?.textContent) {
        try {
          return JSON.parse(sigiScript.textContent);
        } catch {}
      }

      // Pattern 4: Look for any script tag with large JSON blob
      const scripts = document.querySelectorAll('script[type="application/json"]');
      for (const script of scripts) {
        if (script.textContent && script.textContent.length > 1000) {
          try {
            return JSON.parse(script.textContent);
          } catch {}
        }
      }

      return null;
    });
  }

  /**
   * Extract video data from the embedded JSON based on page type.
   */
  private extractVideosFromData(data: any, type: string): TikTokVideo[] {
    const videos: TikTokVideo[] = [];

    // Try various known data structures
    const candidates = [
      // __UNIVERSAL_DATA_FOR_REHYDRATION__ paths
      data?.__DEFAULT_SCOPE__?.['webapp.video-detail']?.itemInfo?.itemStruct,
      data?.__DEFAULT_SCOPE__?.['webapp.user-detail']?.userInfo,
      // ItemModule pattern (SIGI_STATE)
      data?.ItemModule,
      // __NEXT_DATA__ paths
      data?.props?.pageProps?.items,
      data?.props?.pageProps?.itemList,
      data?.props?.pageProps?.itemInfo?.itemStruct,
    ];

    // Handle ItemModule (object with video IDs as keys)
    if (data?.ItemModule && typeof data.ItemModule === 'object') {
      for (const [id, item] of Object.entries(data.ItemModule)) {
        const video = this.normalizeVideoItem(item as any);
        if (video) videos.push(video);
      }
    }

    // Handle arrays of items
    for (const candidate of candidates) {
      if (Array.isArray(candidate)) {
        for (const item of candidate) {
          const video = this.normalizeVideoItem(item);
          if (video) videos.push(video);
        }
      } else if (candidate && typeof candidate === 'object' && candidate.id) {
        // Single video item
        const video = this.normalizeVideoItem(candidate);
        if (video) videos.push(video);
      }
    }

    // Deep search for itemList arrays anywhere in the data
    if (videos.length === 0) {
      this.deepFindItems(data, videos, 0);
    }

    return videos;
  }

  /**
   * Recursively search for itemList/items arrays in nested data.
   */
  private deepFindItems(obj: any, results: TikTokVideo[], depth: number): void {
    if (depth > 5 || !obj || typeof obj !== 'object') return;

    if (Array.isArray(obj)) {
      // Check if this array contains video-like objects
      for (const item of obj) {
        if (item?.id && (item?.stats || item?.video || item?.desc !== undefined)) {
          const video = this.normalizeVideoItem(item);
          if (video) results.push(video);
        }
      }
      return;
    }

    for (const key of Object.keys(obj)) {
      if (key === 'itemList' || key === 'items' || key === 'videoList') {
        if (Array.isArray(obj[key])) {
          for (const item of obj[key]) {
            const video = this.normalizeVideoItem(item);
            if (video) results.push(video);
          }
        }
      } else {
        this.deepFindItems(obj[key], results, depth + 1);
      }
    }
  }

  /**
   * Extract video info from DOM elements as a fallback.
   */
  private async extractVideosFromDOM(page: Page): Promise<TikTokVideo[]> {
    return page.evaluate(() => {
      const videos: any[] = [];

      // TikTok renders video cards with data attributes and links
      const videoLinks = document.querySelectorAll('a[href*="/video/"]');

      for (const link of videoLinks) {
        const href = (link as HTMLAnchorElement).href;
        const match = href.match(/\/@([^/]+)\/video\/(\d+)/);
        if (!match) continue;

        const [, username, videoId] = match;

        // Try to extract stats from nearby elements
        const card = link.closest('[class*="DivItem"], [class*="video-feed"], [data-e2e]') || link.parentElement;
        if (!card) continue;

        // Get view count from the card if visible
        const statsEl = card.querySelector('[data-e2e="video-views"], [class*="video-count"]');
        const viewText = statsEl?.textContent || '';

        const parseCount = (text: string): number => {
          const clean = text.trim().toLowerCase();
          if (clean.endsWith('m')) return parseFloat(clean) * 1_000_000;
          if (clean.endsWith('k')) return parseFloat(clean) * 1_000;
          return parseInt(clean.replace(/\D/g, '')) || 0;
        };

        // Get description from aria-label or nearby text
        const desc = link.getAttribute('aria-label') ||
          card.querySelector('[class*="desc"], [class*="caption"]')?.textContent || '';

        videos.push({
          id: videoId,
          description: desc,
          hashtags: [],
          mentions: [],
          author: {
            id: '',
            username,
            nickname: '',
            bio: '',
            followers: 0,
            following: 0,
            totalLikes: 0,
            videoCount: 0,
            verified: false,
            avatarUrl: '',
          },
          music: { id: '', title: '', author: '', isOriginal: false, duration: 0, playUrl: '', coverUrl: '' },
          views: parseCount(viewText),
          likes: 0,
          shares: 0,
          comments: 0,
          durationSeconds: 0,
          createdAt: 0,
          videoUrl: '',
          thumbnailUrl: '',
          webUrl: href,
          scrapedAt: new Date().toISOString(),
          source: 'playwright',
        });
      }

      return videos;
    });
  }

  /**
   * Extract user info from page data.
   */
  private extractUserInfo(data: any, username: string): TikTokAuthor | null {
    // Try various data paths
    const userPaths = [
      data?.__DEFAULT_SCOPE__?.['webapp.user-detail']?.userInfo?.user,
      data?.props?.pageProps?.userInfo?.user,
      data?.UserModule?.users?.[username],
    ];

    const statsPaths = [
      data?.__DEFAULT_SCOPE__?.['webapp.user-detail']?.userInfo?.stats,
      data?.props?.pageProps?.userInfo?.stats,
      data?.UserModule?.stats?.[username],
    ];

    let user: any = null;
    let stats: any = null;

    for (const path of userPaths) {
      if (path) { user = path; break; }
    }
    for (const path of statsPaths) {
      if (path) { stats = path; break; }
    }

    if (!user) return null;

    return {
      id: user.id || '',
      username: user.uniqueId || username,
      nickname: user.nickname || '',
      bio: user.signature || '',
      followers: stats?.followerCount || 0,
      following: stats?.followingCount || 0,
      totalLikes: stats?.heartCount || stats?.heart || 0,
      videoCount: stats?.videoCount || 0,
      verified: user.verified || false,
      avatarUrl: user.avatarLarger || user.avatarMedium || '',
    };
  }

  // ── Video normalization ──

  private normalizeVideoItem(raw: any): TikTokVideo | null {
    if (!raw || !raw.id) return null;

    try {
      const author = raw.author || {};
      const stats = raw.stats || {};
      const music = raw.music || {};
      const video = raw.video || {};

      // Extract hashtags
      const hashtags: string[] = [];
      if (raw.challenges) {
        for (const c of raw.challenges) {
          if (c.title) hashtags.push(c.title);
        }
      }
      if (raw.textExtra) {
        for (const t of raw.textExtra) {
          if (t.hashtagName) hashtags.push(t.hashtagName);
        }
      }
      // Also parse from description
      const descTags = (raw.desc || '').match(/#(\w+)/g) || [];
      for (const tag of descTags) {
        const clean = tag.replace('#', '');
        if (!hashtags.includes(clean)) hashtags.push(clean);
      }

      // Extract mentions
      const mentions: string[] = [];
      if (raw.textExtra) {
        for (const t of raw.textExtra) {
          if (t.userUniqueId) mentions.push(t.userUniqueId);
        }
      }

      const authorData: TikTokAuthor = {
        id: author.id || raw.authorId || '',
        username: author.uniqueId || raw.authorUniqueId || '',
        nickname: author.nickname || '',
        bio: author.signature || '',
        followers: author.followerCount || 0,
        following: author.followingCount || 0,
        totalLikes: author.heartCount || 0,
        videoCount: author.videoCount || 0,
        verified: author.verified || false,
        avatarUrl: author.avatarLarger || author.avatarMedium || '',
      };

      const musicData: TikTokMusic = {
        id: String(music.id || ''),
        title: music.title || '',
        author: music.authorName || '',
        isOriginal: music.original || false,
        duration: music.duration || 0,
        playUrl: music.playUrl || '',
        coverUrl: music.coverLarge || music.coverMedium || '',
      };

      return {
        id: String(raw.id),
        description: raw.desc || raw.description || '',
        hashtags: [...new Set(hashtags)],
        mentions: [...new Set(mentions)],
        author: authorData,
        music: musicData,
        views: stats.playCount || raw.playCount || 0,
        likes: stats.diggCount || raw.diggCount || 0,
        shares: stats.shareCount || raw.shareCount || 0,
        comments: stats.commentCount || raw.commentCount || 0,
        durationSeconds: video.duration || raw.duration || 0,
        createdAt: raw.createTime || 0,
        videoUrl: video.playAddr || video.downloadAddr || '',
        thumbnailUrl: video.cover || video.originCover || video.dynamicCover || '',
        webUrl: authorData.username && raw.id
          ? `https://www.tiktok.com/@${authorData.username}/video/${raw.id}`
          : '',
        scrapedAt: new Date().toISOString(),
        source: 'playwright',
        rawJson: JSON.stringify(raw),
      };
    } catch {
      return null;
    }
  }

  // ── Browser management ──

  private async ensureBrowser(): Promise<void> {
    if (!this.browser) {
      this.browser = await chromium.launch({
        headless: true,
        args: [
          '--disable-blink-features=AutomationControlled',
          '--disable-infobars',
          '--no-sandbox',
          '--disable-setuid-sandbox',
          '--disable-dev-shm-usage',
        ],
      });
    }

    if (!this.context) {
      const ua = USER_AGENTS[Math.floor(Math.random() * USER_AGENTS.length)];
      this.context = await this.browser.newContext({
        userAgent: ua,
        viewport: { width: 1920, height: 1080 },
        locale: 'en-US',
        timezoneId: 'America/New_York',
        bypassCSP: true,
      });
    }
  }

  private async getPage(): Promise<Page> {
    await this.ensureBrowser();
    const page = await this.context!.newPage();

    // Block unnecessary resources to speed up loading
    await page.route('**/*', (route) => {
      const type = route.request().resourceType();
      if (['media', 'font', 'image'].includes(type)) {
        return route.abort();
      }
      return route.continue();
    });

    return page;
  }

  private async dismissModals(page: Page): Promise<void> {
    try {
      // Common TikTok modals/banners
      const selectors = [
        'button[class*="cookie"]',
        '[data-e2e="modal-close-inner-button"]',
        'button:has-text("Accept all")',
        'button:has-text("Decline optional")',
        '[class*="DivCloseIcon"]',
      ];

      for (const selector of selectors) {
        const el = page.locator(selector).first();
        if (await el.isVisible({ timeout: 1000 }).catch(() => false)) {
          await el.click().catch(() => {});
          await this.randomDelay(300, 600);
        }
      }
    } catch {
      // Modal dismissal is best-effort
    }
  }

  private randomDelay(min: number, max: number): Promise<void> {
    const ms = min + Math.random() * (max - min);
    return new Promise((resolve) => setTimeout(resolve, ms));
  }
}
