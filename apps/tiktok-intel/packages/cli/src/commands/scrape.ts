import { Command } from 'commander';
import chalk from 'chalk';
import ora from 'ora';
import { createScraper } from '@tiktok-intel/scraper';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository } from '@tiktok-intel/db';
import { formatNumber } from '@tiktok-intel/shared';

function getScraperFromEnv() {
  return createScraper({
    tiktokApiKey: process.env.TIKTOK_API_KEY,
    tiktokApiProvider: process.env.TIKTOK_API_PROVIDER || 'ensembledata',
  });
}

export function registerScrapeCommands(program: Command): void {
  const scrape = program
    .command('scrape')
    .description('Scrape TikTok videos by user, hashtag, or trending');

  // ── scrape user <username> ──
  scrape
    .command('user <username>')
    .description('Scrape videos from a TikTok user')
    .option('-l, --limit <number>', 'Number of videos to scrape', '50')
    .option('-s, --sort <type>', 'Sort by: views, likes, shares, recent', 'views')
    .action(async (username: string, opts) => {
      const spinner = ora(`Scraping @${username}...`).start();
      try {
        const scraper = getScraperFromEnv();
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

        // Print summary
        if (result.videos.length > 0) {
          console.log('');
          console.log(chalk.bold('Top 5 by views:'));
          const top = result.videos
            .sort((a, b) => b.views - a.views)
            .slice(0, 5);

          for (const v of top) {
            console.log(
              `  ${chalk.dim(v.id.slice(0, 8))}  ${formatNumber(v.views)} views  ${formatNumber(v.likes)} likes  ${chalk.dim(v.description.slice(0, 60))}`
            );
          }

          if (result.hasMore) {
            console.log(chalk.dim(`\n  More videos available. Increase --limit to fetch more.`));
          }
        }
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── scrape hashtag <tag> ──
  scrape
    .command('hashtag <tag>')
    .description('Scrape videos by hashtag')
    .option('-l, --limit <number>', 'Number of videos to scrape', '50')
    .option('-s, --sort <type>', 'Sort by: views, likes, shares, recent', 'views')
    .action(async (tag: string, opts) => {
      const cleanTag = tag.replace(/^#/, '');
      const spinner = ora(`Scraping #${cleanTag}...`).start();
      try {
        const scraper = getScraperFromEnv();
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

        if (result.videos.length > 0) {
          console.log('');
          console.log(chalk.bold('Top 5 by views:'));
          const top = result.videos
            .sort((a, b) => b.views - a.views)
            .slice(0, 5);

          for (const v of top) {
            console.log(
              `  ${chalk.dim(v.id.slice(0, 8))}  ${formatNumber(v.views)} views  @${chalk.cyan(v.author.username)}  ${chalk.dim(v.description.slice(0, 50))}`
            );
          }
        }
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── scrape trending ──
  scrape
    .command('trending')
    .description('Scrape trending videos')
    .option('-l, --limit <number>', 'Number of videos to scrape', '50')
    .option('-r, --region <code>', 'Region code (US, GB, etc.)', 'US')
    .action(async (opts) => {
      const spinner = ora(`Scraping trending in ${opts.region}...`).start();
      try {
        const scraper = getScraperFromEnv();
        const result = await scraper.scrapeTrending({
          limit: parseInt(opts.limit),
          region: opts.region,
        });

        spinner.text = `Saving ${result.videos.length} videos to database...`;
        const db = getDb();
        const repo = new VideoRepository(db);
        const saved = repo.upsertMany(result.videos);

        spinner.succeed(
          `Scraped ${chalk.green(saved)} trending videos (${opts.region}) via ${chalk.dim(result.source)}`
        );

        if (result.videos.length > 0) {
          console.log('');
          console.log(chalk.bold('Top 5 trending:'));
          const top = result.videos.slice(0, 5);

          for (const v of top) {
            console.log(
              `  ${chalk.dim(v.id.slice(0, 8))}  ${formatNumber(v.views)} views  @${chalk.cyan(v.author.username)}  ${chalk.dim(v.description.slice(0, 50))}`
            );
          }
        }
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });
}
