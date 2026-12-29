import { Command } from 'commander';
import chalk from 'chalk';
import ora from 'ora';
import { createScraper } from '@tiktok-intel/scraper';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository } from '@tiktok-intel/db';
import { formatNumber } from '@tiktok-intel/shared';

function getScraperFromEnv() {
  // Playwright is always available (no key needed).
  // If TIKTOK_API_KEY is set, paid API is used as primary with Playwright fallback.
  return createScraper({
    tiktokApiKey: process.env.TIKTOK_API_KEY,
    tiktokApiProvider: process.env.TIKTOK_API_PROVIDER || 'ensembledata',
  });
}

export function registerScrapeCommands(program: Command): void {
  const scrape = program
    .command('scrape')
    .description('Scrape TikTok videos by user, hashtag, or trending (no API key required)');

  // ── scrape user <username> ──
  scrape
    .command('user <username>')
    .description('Scrape videos from a TikTok user')
    .option('-l, --limit <number>', 'Number of videos to scrape', '30')
    .option('-s, --sort <type>', 'Sort by: views, likes, shares, recent', 'views')
    .action(async (username: string, opts) => {
      const spinner = ora(`Scraping @${username} (launching browser)...`).start();
      const scraper = getScraperFromEnv();
      try {
        const result = await scraper.scrapeUser(username, {
          limit: parseInt(opts.limit),
          sort: opts.sort,
        });

        spinner.text = `Saving ${result.videos.length} videos to database...`;
        const db = getDb();
        const repo = new VideoRepository(db);
        const saved = repo.upsertMany(result.videos);

        spinner.succeed(
          `Scraped ${chalk.green(saved)} videos from @${chalk.cyan(username)} via ${chalk.dim(result.source)}`
        );

        printTopVideos(result.videos, result.hasMore);
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      } finally {
        await scraper.close();
      }
    });

  // ── scrape hashtag <tag> ──
  scrape
    .command('hashtag <tag>')
    .description('Scrape videos by hashtag')
    .option('-l, --limit <number>', 'Number of videos to scrape', '30')
    .option('-s, --sort <type>', 'Sort by: views, likes, shares, recent', 'views')
    .action(async (tag: string, opts) => {
      const cleanTag = tag.replace(/^#/, '');
      const spinner = ora(`Scraping #${cleanTag} (launching browser)...`).start();
      const scraper = getScraperFromEnv();
      try {
        const result = await scraper.scrapeHashtag(cleanTag, {
          limit: parseInt(opts.limit),
          sort: opts.sort,
        });

        spinner.text = `Saving ${result.videos.length} videos to database...`;
        const db = getDb();
        const repo = new VideoRepository(db);
        const saved = repo.upsertMany(result.videos);

        spinner.succeed(
          `Scraped ${chalk.green(saved)} videos for #${chalk.cyan(cleanTag)} via ${chalk.dim(result.source)}`
        );

        printTopVideos(result.videos);
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      } finally {
        await scraper.close();
      }
    });

  // ── scrape trending ──
  scrape
    .command('trending')
    .description('Scrape trending/explore videos')
    .option('-l, --limit <number>', 'Number of videos to scrape', '30')
    .option('-r, --region <code>', 'Region code (US, GB, etc.)', 'US')
    .action(async (opts) => {
      const spinner = ora(`Scraping trending (launching browser)...`).start();
      const scraper = getScraperFromEnv();
      try {
        const result = await scraper.scrapeTrending({
          limit: parseInt(opts.limit),
          region: opts.region,
        });

        spinner.text = `Saving ${result.videos.length} videos to database...`;
        const db = getDb();
        const repo = new VideoRepository(db);
        const saved = repo.upsertMany(result.videos);

        spinner.succeed(
          `Scraped ${chalk.green(saved)} trending videos via ${chalk.dim(result.source)}`
        );

        printTopVideos(result.videos);
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      } finally {
        await scraper.close();
      }
    });
}

function printTopVideos(videos: any[], hasMore = false): void {
  if (videos.length === 0) {
    console.log(chalk.yellow('\n  No videos found. TikTok may have blocked the request.\n'));
    return;
  }

  console.log('');
  console.log(chalk.bold('Top 5 by views:'));
  const top = [...videos]
    .sort((a, b) => b.views - a.views)
    .slice(0, 5);

  for (const v of top) {
    const views = v.views > 0 ? formatNumber(v.views) + ' views' : 'views N/A';
    const author = v.author?.username ? `@${chalk.cyan(v.author.username)}` : '';
    const desc = (v.description || '').slice(0, 55);
    console.log(`  ${chalk.dim(v.id.slice(0, 10))}  ${views}  ${author}  ${chalk.dim(desc)}`);
  }

  if (hasMore) {
    console.log(chalk.dim(`\n  More videos available. Increase --limit to fetch more.`));
  }
  console.log('');
}
