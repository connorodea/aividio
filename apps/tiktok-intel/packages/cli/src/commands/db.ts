import { Command } from 'commander';
import chalk from 'chalk';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository } from '@tiktok-intel/db';
import { formatNumber } from '@tiktok-intel/shared';

export function registerDbCommands(program: Command): void {
  const db = program
    .command('db')
    .description('Database management and stats');

  // ── db stats ──
  db.command('stats')
    .description('Show database statistics')
    .action(() => {
      try {
        const database = getDb();
        const repo = new VideoRepository(database);
        const stats = repo.getStats();

        console.log(chalk.bold('\nTikTok Intel Database Stats\n'));
        console.log(`  Videos:    ${chalk.green(formatNumber(stats.totalVideos))}`);
        console.log(`  Analyses:  ${chalk.green(formatNumber(stats.totalAnalyses))}`);
        console.log(`  Briefs:    ${chalk.green(formatNumber(stats.totalBriefs))}`);

        if (stats.sourceBreakdown.length > 0) {
          console.log(chalk.bold('\n  Sources:'));
          for (const s of stats.sourceBreakdown) {
            console.log(`    ${s.source}: ${chalk.cyan(formatNumber(s.count))}`);
          }
        }

        if (stats.topHashtags.length > 0) {
          console.log(chalk.bold('\n  Top Hashtags:'));
          for (const h of stats.topHashtags) {
            console.log(`    #${h.hashtag}: ${chalk.cyan(String(h.count))} videos`);
          }
        }

        console.log('');
      } catch (err: any) {
        console.error(chalk.red(`Error: ${err.message}`));
        process.exit(1);
      }
    });

  // ── db top ──
  db.command('top')
    .description('Show top performing videos in the database')
    .option('-l, --limit <number>', 'Number of results', '20')
    .option('-s, --sort <type>', 'Sort by: views, likes, shares, comments', 'views')
    .option('--min-views <number>', 'Minimum view count', '0')
    .action((opts) => {
      try {
        const database = getDb();
        const repo = new VideoRepository(database);
        const videos = repo.getTop(
          opts.sort as any,
          parseInt(opts.limit),
          parseInt(opts.minViews)
        );

        if (videos.length === 0) {
          console.log(chalk.yellow('\nNo videos in database. Run `tiktok-intel scrape` first.\n'));
          return;
        }

        console.log(chalk.bold(`\nTop ${videos.length} videos by ${opts.sort}:\n`));

        for (let i = 0; i < videos.length; i++) {
          const v = videos[i];
          console.log(
            `  ${chalk.dim(`${i + 1}.`)} ${formatNumber(v.views)} views | ${formatNumber(v.likes)} likes | ${formatNumber(v.shares)} shares`
          );
          console.log(
            `     @${chalk.cyan(v.author.username)}  ${chalk.dim(v.description.slice(0, 70))}`
          );
          if (v.hashtags.length > 0) {
            console.log(
              `     ${v.hashtags.slice(0, 5).map(h => chalk.blue(`#${h}`)).join(' ')}`
            );
          }
          console.log('');
        }
      } catch (err: any) {
        console.error(chalk.red(`Error: ${err.message}`));
        process.exit(1);
      }
    });

  // ── db export ──
  db.command('export')
    .description('Export database to JSON or CSV')
    .option('-f, --format <type>', 'Export format: json, csv', 'json')
    .option('-o, --output <path>', 'Output file path')
    .option('-l, --limit <number>', 'Max videos to export', '0')
    .action((opts) => {
      try {
        const database = getDb();
        const repo = new VideoRepository(database);
        const limit = parseInt(opts.limit) || 10000;
        const videos = repo.getTop('views', limit);

        if (videos.length === 0) {
          console.log(chalk.yellow('\nNo videos to export.\n'));
          return;
        }

        if (opts.format === 'json') {
          const data = JSON.stringify(videos, null, 2);
          if (opts.output) {
            require('fs').writeFileSync(opts.output, data);
            console.log(chalk.green(`Exported ${videos.length} videos to ${opts.output}`));
          } else {
            console.log(data);
          }
        } else if (opts.format === 'csv') {
          const headers = 'id,author,description,hashtags,views,likes,shares,comments,duration,created_at,web_url';
          const rows = videos.map((v) =>
            [
              v.id,
              v.author.username,
              `"${v.description.replace(/"/g, '""').slice(0, 200)}"`,
              `"${v.hashtags.join(';')}"`,
              v.views,
              v.likes,
              v.shares,
              v.comments,
              v.durationSeconds,
              v.createdAt,
              v.webUrl,
            ].join(',')
          );
          const csv = [headers, ...rows].join('\n');

          if (opts.output) {
            require('fs').writeFileSync(opts.output, csv);
            console.log(chalk.green(`Exported ${videos.length} videos to ${opts.output}`));
          } else {
            console.log(csv);
          }
        }
      } catch (err: any) {
        console.error(chalk.red(`Error: ${err.message}`));
        process.exit(1);
      }
    });
}
