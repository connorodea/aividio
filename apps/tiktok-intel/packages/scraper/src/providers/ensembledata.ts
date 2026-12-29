import { request } from 'undici';
import type {
  ScrapeOptions,
  ScrapeResult,
  TikTokAuthor,
  TikTokVideo,
  TikTokMusic,
} from '@tiktok-intel/shared';
import { ScraperProvider } from './base';

const RAPIDAPI_HOST = 'tiktok-scraper7.p.rapidapi.com';
const BASE_URL = `https://${RAPIDAPI_HOST}`;

/**
 * Ensembledata / TikTok Scraper API via RapidAPI.
 * Primary data source — handles anti-bot, signing, proxies on their end.
 */
export class EnsembledataProvider extends ScraperProvider {
  readonly name = 'ensembledata';
  private apiKey: string;

  constructor(apiKey: string) {
    super();
    this.apiKey = apiKey;
  }

  async scrapeUser(username: string, options: ScrapeOptions): Promise<ScrapeResult> {
    const params = new URLSearchParams({
      unique_id: username,
      count: String(options.limit),
    });
    if (options.sort) params.set('sort_type', this.mapSort(options.sort));

    const data = await this.fetch(`/user/posts?${params}`);
    return this.normalizeResult(data, 'user');
  }

  async scrapeHashtag(hashtag: string, options: ScrapeOptions): Promise<ScrapeResult> {
    const cleanTag = hashtag.replace(/^#/, '');
    const params = new URLSearchParams({
      name: cleanTag,
      count: String(options.limit),
    });
    if (options.sort) params.set('sort_type', this.mapSort(options.sort));

    const data = await this.fetch(`/challenge/posts?${params}`);
    return this.normalizeResult(data, 'hashtag');
  }

  async scrapeTrending(options: ScrapeOptions): Promise<ScrapeResult> {
    const params = new URLSearchParams({
      count: String(options.limit),
      region: options.region || 'US',
    });

    const data = await this.fetch(`/feed/list?${params}`);
    return this.normalizeResult(data, 'trending');
  }

  async getUserInfo(username: string): Promise<TikTokAuthor | null> {
    try {
      const data = await this.fetch(`/user/info?unique_id=${encodeURIComponent(username)}`);
      if (!data?.data?.user) return null;

      const user = data.data.user;
      const stats = data.data.stats || {};

      return {
        id: user.id || '',
        username: user.uniqueId || username,
        nickname: user.nickname || '',
        bio: user.signature || '',
        followers: stats.followerCount || 0,
        following: stats.followingCount || 0,
        totalLikes: stats.heartCount || 0,
        videoCount: stats.videoCount || 0,
        verified: user.verified || false,
        avatarUrl: user.avatarLarger || '',
      };
    } catch {
      return null;
    }
  }

  async isAvailable(): Promise<boolean> {
    try {
      // Lightweight endpoint to test connectivity
      await this.fetch('/feed/list?count=1&region=US');
      return true;
    } catch {
      return false;
    }
  }

  // ── Private Helpers ──

  private async fetch(path: string): Promise<any> {
    const { statusCode, body } = await request(`${BASE_URL}${path}`, {
      method: 'GET',
      headers: {
        'x-rapidapi-key': this.apiKey,
        'x-rapidapi-host': RAPIDAPI_HOST,
      },
    });

    const text = await body.text();

    if (statusCode !== 200) {
      throw new Error(`Ensembledata API error ${statusCode}: ${text.slice(0, 200)}`);
    }

    return JSON.parse(text);
  }

  private normalizeResult(data: any, type: string): ScrapeResult {
    const items = data?.data?.videos || data?.data?.items || data?.data || [];
    const videos: TikTokVideo[] = [];

    for (const item of Array.isArray(items) ? items : []) {
      try {
        videos.push(this.normalizeVideo(item));
      } catch {
        // Skip malformed entries
        continue;
      }
    }

    return {
      videos,
      hasMore: !!data?.hasMore || !!data?.data?.hasMore,
      cursor: data?.cursor || data?.data?.cursor,
      source: 'ensembledata',
    };
  }

  private normalizeVideo(raw: any): TikTokVideo {
    const author = raw.author || {};
    const stats = raw.stats || {};
    const music = raw.music || {};
    const video = raw.video || {};

    const authorData: TikTokAuthor = {
      id: author.id || '',
      username: author.uniqueId || author.unique_id || '',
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

    // Extract hashtags from challenges or description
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

    // Extract mentions
    const mentions: string[] = [];
    if (raw.textExtra) {
      for (const t of raw.textExtra) {
        if (t.userUniqueId) mentions.push(t.userUniqueId);
      }
    }

    return {
      id: raw.id || String(raw.aweme_id || ''),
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
      thumbnailUrl: video.cover || video.originCover || '',
      webUrl: raw.id ? `https://www.tiktok.com/@${authorData.username}/video/${raw.id}` : '',
      scrapedAt: new Date().toISOString(),
      source: 'ensembledata',
      rawJson: JSON.stringify(raw),
    };
  }

  private mapSort(sort: string): string {
    switch (sort) {
      case 'views': return '1';
      case 'likes': return '0';
      default: return '0';
    }
  }
}
