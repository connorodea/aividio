import { Command } from 'commander';
import chalk from 'chalk';
import * as fs from 'fs';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository, AnalysisRepository, CreativeRepository } from '@tiktok-intel/db';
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
    .description('Export videos, analyses, or briefs to JSON or CSV')
    .option('-t, --type <type>', 'Data type: videos, analyses, briefs, all', 'videos')
    .option('-f, --format <type>', 'Export format: json, csv', 'json')
    .option('-o, --output <path>', 'Output file path')
    .option('-l, --limit <number>', 'Max records to export', '0')
    .action((opts) => {
      try {
        const database = getDb();
        const limit = parseInt(opts.limit) || 10000;
        const exportType = opts.type;

        const writeOutput = (data: string, label: string, count: number) => {
          if (opts.output) {
            fs.writeFileSync(opts.output, data);
            console.log(chalk.green(`Exported ${count} ${label} to ${opts.output}`));
          } else {
            console.log(data);
          }
        };

        if (exportType === 'videos' || exportType === 'all') {
          const repo = new VideoRepository(database);
          const videos = repo.getTop('views', limit);
          if (videos.length === 0 && exportType === 'videos') {
            console.log(chalk.yellow('\nNo videos to export.\n'));
            return;
          }

          if (opts.format === 'json') {
            writeOutput(JSON.stringify(exportType === 'all' ? { videos } : videos, null, 2), 'videos', videos.length);
          } else {
            const headers = 'id,author,description,hashtags,views,likes,shares,comments,duration,created_at,web_url';
            const rows = videos.map((v) =>
              [v.id, v.author.username, `"${v.description.replace(/"/g, '""').slice(0, 200)}"`, `"${v.hashtags.join(';')}"`, v.views, v.likes, v.shares, v.comments, v.durationSeconds, v.createdAt, v.webUrl].join(',')
            );
            writeOutput([headers, ...rows].join('\n'), 'videos', videos.length);
          }
          if (exportType !== 'all') return;
        }

        if (exportType === 'analyses' || exportType === 'all') {
          const videoRepo = new VideoRepository(database);
          const analysisRepo = new AnalysisRepository(database);
          const videos = videoRepo.getTop('views', limit);
          const analysisMap = analysisRepo.getForVideos(videos.map(v => v.id));

          const analyses = [...analysisMap.entries()].map(([, a]) => a);
          if (analyses.length === 0 && exportType === 'analyses') {
            console.log(chalk.yellow('\nNo analyses to export.\n'));
            return;
          }

          if (opts.format === 'json') {
            const data = exportType === 'all' ? analyses : analyses;
            const suffix = opts.output && exportType === 'all' ? opts.output.replace(/\.\w+$/, '_analyses.json') : opts.output;
            if (suffix) {
              fs.writeFileSync(suffix, JSON.stringify(data, null, 2));
              console.log(chalk.green(`Exported ${analyses.length} analyses to ${suffix}`));
            } else {
              console.log(JSON.stringify(data, null, 2));
            }
          } else {
            const headers = 'video_id,hook_type,hook_effectiveness,format,pacing,cta_type,engagement_tier,target_demographic,is_ad,virality_driver,replicability';
            const rows = analyses.map(a => [
              a.videoId, a.hook?.type, a.hook?.effectiveness, a.structure?.format, a.structure?.pacing,
              a.structure?.ctaType, a.engagement?.tier, `"${(a.contentSignals?.targetDemographic || '').replace(/"/g, '')}"`,
              a.adSignals?.isLikelyAd ? 'yes' : 'no', a.viralityFactors?.primaryDriver || '', a.viralityFactors?.replicabilityScore || '',
            ].join(','));
            const csv = [headers, ...rows].join('\n');
            const suffix = opts.output && exportType === 'all' ? opts.output.replace(/\.\w+$/, '_analyses.csv') : opts.output;
            if (suffix) {
              fs.writeFileSync(suffix, csv);
              console.log(chalk.green(`Exported ${analyses.length} analyses to ${suffix}`));
            } else {
              console.log(csv);
            }
          }
          if (exportType !== 'all') return;
        }

        if (exportType === 'briefs' || exportType === 'all') {
          const creativeRepo = new CreativeRepository(database);
          const briefList = creativeRepo.listAll(limit);

          if (briefList.length === 0 && exportType === 'briefs') {
            console.log(chalk.yellow('\nNo briefs to export.\n'));
            return;
          }

          const briefs = briefList.map(b => creativeRepo.getById(b.id)).filter(Boolean);
          if (opts.format === 'json') {
            const suffix = opts.output && exportType === 'all' ? opts.output.replace(/\.\w+$/, '_briefs.json') : opts.output;
            if (suffix) {
              fs.writeFileSync(suffix, JSON.stringify(briefs, null, 2));
              console.log(chalk.green(`Exported ${briefs.length} briefs to ${suffix}`));
            } else {
              console.log(JSON.stringify(briefs, null, 2));
            }
          } else {
            const headers = 'niche,product,hook_type,hook_script,total_duration,cta_type,model,prompt_version';
            const rows = briefs.map(b => b ? [
              b.niche, `"${b.product.replace(/"/g, '')}"`, b.hook.type, `"${b.hook.script.replace(/"/g, '')}"`,
              b.totalDurationSeconds, b.cta.type, b.model, b.promptVersion,
            ].join(',') : '');
            const csv = [headers, ...rows.filter(Boolean)].join('\n');
            const suffix = opts.output && exportType === 'all' ? opts.output.replace(/\.\w+$/, '_briefs.csv') : opts.output;
            if (suffix) {
              fs.writeFileSync(suffix, csv);
              console.log(chalk.green(`Exported ${briefs.length} briefs to ${suffix}`));
            } else {
              console.log(csv);
            }
          }
        }
      } catch (err: any) {
        console.error(chalk.red(`Error: ${err.message}`));
        process.exit(1);
      }
    });
}
