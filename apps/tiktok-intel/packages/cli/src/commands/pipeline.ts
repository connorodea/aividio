import { Command } from 'commander';
import chalk from 'chalk';
import ora from 'ora';
import { createScraper } from '@tiktok-intel/scraper';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository, AnalysisRepository, CreativeRepository } from '@tiktok-intel/db';
import { formatNumber } from '@tiktok-intel/shared';

export function registerPipelineCommands(program: Command): void {
  const pipeline = program
    .command('pipeline')
    .description('Run the full intelligence pipeline: scrape → analyze → generate');

  // ── pipeline run ──
  pipeline
    .command('run')
    .description('Execute the full pipeline for a niche')
    .requiredOption('--niche <niche>', 'Target niche keyword or hashtag')
    .requiredOption('--product <description>', 'Your product/service description')
    .option('-l, --limit <number>', 'Videos to scrape', '50')
    .option('-d, --depth <level>', 'Analysis depth: quick, standard, full', 'standard')
    .option('-m, --model <model>', 'Claude model', 'claude-sonnet-4-20250514')
    .action(async (opts) => {
      const startTime = Date.now();
      console.log(chalk.bold.cyan('\n  TikTok Intel Pipeline\n'));
      console.log(`  Niche:   ${chalk.white(opts.niche)}`);
      console.log(`  Product: ${chalk.white(opts.product)}`);
      console.log(`  Depth:   ${chalk.white(opts.depth)}`);
      console.log('');

      const db = getDb();
      const videoRepo = new VideoRepository(db);
      const analysisRepo = new AnalysisRepository(db);
      const creativeRepo = new CreativeRepository(db);

      // ── Step 1: Scrape ──
      const spinner = ora('Step 1/4: Scraping TikTok data (launching browser)...').start();
      const scraper = createScraper({
        tiktokApiKey: process.env.TIKTOK_API_KEY,
        tiktokApiProvider: process.env.TIKTOK_API_PROVIDER,
      });
      try {
        const result = await scraper.scrapeHashtag(opts.niche, {
          limit: parseInt(opts.limit),
          sort: 'views',
        });

        const saved = videoRepo.upsertMany(result.videos);
        spinner.succeed(`Step 1/4: Scraped ${chalk.green(String(saved))} videos for "${opts.niche}"`);
      } catch (err: any) {
        spinner.fail(`Step 1/4: Scrape failed — ${chalk.red(err.message)}`);
        console.log(chalk.dim('  Falling back to existing database data...\n'));
      } finally {
        await scraper.close();
      }

      // ── Step 2: Per-Video Analysis ──
      const spinner2 = ora('Step 2/4: Analyzing individual videos...').start();
      try {
        const videos = videoRepo.findByHashtag(opts.niche, parseInt(opts.limit));

        if (videos.length < 3) {
          spinner2.fail(`Step 2/4: Only ${videos.length} videos found. Need at least 3.`);
          process.exit(1);
        }

        const analyzeLimit = opts.depth === 'quick' ? 10 : opts.depth === 'full' ? 50 : 20;
        const toAnalyze = videos
          .filter((v) => !analysisRepo.hasAnalysis(v.id))
          .slice(0, analyzeLimit);

        if (toAnalyze.length > 0) {
          const { analyzeVideo } = await import('@tiktok-intel/analyzer');
          let done = 0;
          for (const video of toAnalyze) {
            spinner2.text = `Step 2/4: Analyzing ${done + 1}/${toAnalyze.length}...`;
            const analysis = await analyzeVideo(video, {
              model: opts.model,
              apiKey: process.env.ANTHROPIC_API_KEY!,
            });
            analysisRepo.saveVideoAnalysis(analysis);
            done++;
          }
        }

        spinner2.succeed(`Step 2/4: ${chalk.green(String(toAnalyze.length))} videos analyzed`);
      } catch (err: any) {
        spinner2.fail(`Step 2/4: Analysis failed — ${chalk.red(err.message)}`);
        process.exit(1);
      }

      // ── Step 3: Trend Analysis ──
      const spinner3 = ora('Step 3/4: Identifying trends and patterns...').start();
      try {
        const videos = videoRepo.findByHashtag(opts.niche, 100);
        const existingAnalyses = analysisRepo.getForVideos(videos.map((v) => v.id));

        const { analyzeTrend } = await import('@tiktok-intel/analyzer');
        const trend = await analyzeTrend(videos, existingAnalyses, {
          niche: opts.niche,
          model: opts.model,
          apiKey: process.env.ANTHROPIC_API_KEY!,
        });

        analysisRepo.saveTrendAnalysis(trend, videos.map((v) => v.id));
        spinner3.succeed(`Step 3/4: Trend analysis complete — ${colorSignal(trend.saturationSignal)}`);
      } catch (err: any) {
        spinner3.fail(`Step 3/4: Trend analysis failed — ${chalk.red(err.message)}`);
      }

      // ── Step 4: Creative Brief Generation ──
      const spinner4 = ora('Step 4/4: Generating creative brief...').start();
      try {
        const videos = videoRepo.findByHashtag(opts.niche, 50);
        const existingAnalyses = analysisRepo.getForVideos(videos.map((v) => v.id));

        const { generateBrief } = await import('@tiktok-intel/analyzer');
        const brief = await generateBrief(videos, existingAnalyses, {
          niche: opts.niche,
          product: opts.product,
          model: opts.model,
          apiKey: process.env.ANTHROPIC_API_KEY!,
        });

        const briefId = creativeRepo.save(brief);
        spinner4.succeed(`Step 4/4: Creative brief generated (ID: ${chalk.cyan(String(briefId))})`);

        // Print the full brief
        const elapsed = ((Date.now() - startTime) / 1000).toFixed(1);
        console.log(chalk.dim(`\n  Pipeline completed in ${elapsed}s\n`));

        console.log(chalk.bold(`${'='.repeat(60)}`));
        console.log(chalk.bold.cyan(`  CREATIVE BRIEF: ${opts.niche.toUpperCase()}`));
        console.log(chalk.bold(`${'='.repeat(60)}\n`));

        console.log(chalk.bold('HOOK (first 3 seconds):'));
        console.log(`  Type: ${chalk.cyan(brief.hook.type)}`);
        console.log(`  Script: "${chalk.white(brief.hook.script)}"`);
        console.log(`  Duration: ${brief.hook.durationSeconds}s\n`);

        console.log(chalk.bold('BODY:'));
        for (const scene of brief.body) {
          console.log(`  Scene ${scene.scene} (${scene.durationSeconds}s):`);
          console.log(`    ${scene.description}`);
          if (scene.textOverlay) {
            console.log(`    Text: "${chalk.yellow(scene.textOverlay)}"`);
          }
        }

        console.log(chalk.bold('\nCTA:'));
        console.log(`  Type: ${chalk.cyan(brief.cta.type)}`);
        console.log(`  Script: "${brief.cta.script}"\n`);

        console.log(chalk.bold('MUSIC:'));
        console.log(`  ${brief.music.recommendation}\n`);

        console.log(chalk.bold('HASHTAGS:'));
        console.log(`  ${[...brief.hashtags.trending, ...brief.hashtags.niche].map(h => chalk.blue(`#${h}`)).join(' ')}\n`);

        console.log(chalk.bold('A/B VARIANT:'));
        console.log(`  ${brief.abVariant.change}`);
        console.log(`  ${chalk.dim(brief.abVariant.reasoning)}\n`);

        console.log(`Total duration: ${chalk.cyan(String(brief.totalDurationSeconds))}s`);
        console.log(chalk.bold(`\n${'='.repeat(60)}\n`));
      } catch (err: any) {
        spinner4.fail(`Step 4/4: Brief generation failed — ${chalk.red(err.message)}`);
        process.exit(1);
      }
    });
}

function colorSignal(signal: string): string {
  switch (signal) {
    case 'rising': return chalk.green.bold(signal);
    case 'peaking': return chalk.yellow.bold(signal);
    case 'declining': return chalk.red(signal);
    case 'saturated': return chalk.red.bold(signal);
    default: return signal;
  }
}
