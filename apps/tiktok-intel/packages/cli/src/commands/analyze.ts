import { Command } from 'commander';
import chalk from 'chalk';
import ora from 'ora';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository, AnalysisRepository, ThumbnailRepository } from '@tiktok-intel/db';
import { formatNumber, formatPercentage } from '@tiktok-intel/shared';

export function registerAnalyzeCommands(program: Command): void {
  const analyze = program
    .command('analyze')
    .description('AI-powered analysis of scraped TikTok content');

  // ── analyze video <id> ──
  analyze
    .command('video <videoId>')
    .description('Analyze a single video with AI')
    .option('-m, --model <model>', 'OpenAI model to use', 'gpt-4o')
    .action(async (videoId: string, opts) => {
      const spinner = ora('Analyzing video...').start();
      try {
        const db = getDb();
        const videoRepo = new VideoRepository(db);
        const analysisRepo = new AnalysisRepository(db);

        const video = videoRepo.getById(videoId);
        if (!video) {
          spinner.fail(chalk.red(`Video ${videoId} not found in database. Scrape it first.`));
          process.exit(1);
        }

        // Check for existing analysis
        const existing = analysisRepo.getForVideo(videoId);
        if (existing) {
          spinner.info('Video already analyzed. Showing existing analysis.');
          printVideoAnalysis(existing);
          return;
        }

        // Dynamic import to avoid loading analyzer when not needed
        const { analyzeVideo } = await import('@tiktok-intel/analyzer');
        const analysis = await analyzeVideo(video, {
          model: opts.model,
          apiKey: process.env.OPENAI_API_KEY!,
        });

        analysisRepo.saveVideoAnalysis(analysis);
        spinner.succeed('Video analyzed successfully.');
        printVideoAnalysis(analysis);
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── analyze batch ──
  analyze
    .command('batch')
    .description('Analyze all unanalyzed videos in the database')
    .option('--hashtag <tag>', 'Filter by hashtag')
    .option('--author <username>', 'Filter by author')
    .option('-l, --limit <number>', 'Max videos to analyze', '20')
    .option('--min-views <number>', 'Minimum view count', '0')
    .option('-m, --model <model>', 'OpenAI model to use', 'gpt-4o')
    .action(async (opts) => {
      const spinner = ora('Finding unanalyzed videos...').start();
      try {
        const db = getDb();
        const videoRepo = new VideoRepository(db);

        let videos;
        if (opts.hashtag) {
          videos = videoRepo.findByHashtag(opts.hashtag, parseInt(opts.limit));
        } else if (opts.author) {
          videos = videoRepo.findByAuthor(opts.author, parseInt(opts.limit));
        } else {
          videos = videoRepo.getUnanalyzed('video', parseInt(opts.limit));
        }

        if (opts.minViews) {
          videos = videos.filter((v) => v.views >= parseInt(opts.minViews));
        }

        if (videos.length === 0) {
          spinner.info('No unanalyzed videos found matching criteria.');
          return;
        }

        spinner.text = `Analyzing ${videos.length} videos...`;

        const { analyzeVideo } = await import('@tiktok-intel/analyzer');
        const analysisRepo = new AnalysisRepository(db);
        let completed = 0;

        for (const video of videos) {
          spinner.text = `Analyzing ${completed + 1}/${videos.length} — ${video.id.slice(0, 8)}...`;

          // Skip if already analyzed
          if (analysisRepo.hasAnalysis(video.id)) {
            completed++;
            continue;
          }

          const analysis = await analyzeVideo(video, {
            model: opts.model,
            apiKey: process.env.OPENAI_API_KEY!,
          });
          analysisRepo.saveVideoAnalysis(analysis);
          completed++;
        }

        spinner.succeed(`Analyzed ${chalk.green(completed)} videos.`);
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── analyze trend ──
  analyze
    .command('trend')
    .description('Analyze trends across a niche or hashtag')
    .requiredOption('--niche <niche>', 'Niche or hashtag to analyze')
    .option('--days <number>', 'Look back N days', '7')
    .option('-m, --model <model>', 'OpenAI model to use', 'gpt-4o')
    .action(async (opts) => {
      const spinner = ora(`Analyzing trends for "${opts.niche}"...`).start();
      try {
        const db = getDb();
        const videoRepo = new VideoRepository(db);
        const analysisRepo = new AnalysisRepository(db);

        // Get videos matching the niche (by hashtag or description keyword)
        const videos = videoRepo.findByHashtag(opts.niche, 100);

        if (videos.length < 3) {
          spinner.fail(
            chalk.red(`Only ${videos.length} videos found for "${opts.niche}". Scrape more data first.`)
          );
          process.exit(1);
        }

        // Get existing per-video analyses
        const existingAnalyses = analysisRepo.getForVideos(videos.map((v) => v.id));

        spinner.text = `Running trend analysis on ${videos.length} videos (${existingAnalyses.size} pre-analyzed)...`;

        const { analyzeTrend } = await import('@tiktok-intel/analyzer');
        const trend = await analyzeTrend(videos, existingAnalyses, {
          niche: opts.niche,
          model: opts.model,
          apiKey: process.env.OPENAI_API_KEY!,
        });

        analysisRepo.saveTrendAnalysis(trend, videos.map((v) => v.id));
        spinner.succeed(`Trend analysis complete for "${opts.niche}".`);

        // Print trend summary
        console.log(chalk.bold(`\nTrend Analysis: ${opts.niche}\n`));
        console.log(`  Videos analyzed: ${chalk.green(String(trend.videoCount))}`);
        console.log(`  Saturation: ${colorSignal(trend.saturationSignal)}`);

        if (trend.dominantFormats.length > 0) {
          console.log(chalk.bold('\n  Top Formats:'));
          for (const f of trend.dominantFormats.slice(0, 5)) {
            console.log(`    ${f.format}: ${chalk.cyan(formatPercentage(f.percentage / 100))}`);
          }
        }

        if (trend.topHookPatterns.length > 0) {
          console.log(chalk.bold('\n  Top Hook Patterns:'));
          for (const h of trend.topHookPatterns.slice(0, 5)) {
            console.log(`    ${h.type}: ${chalk.cyan(String(h.count))} videos, avg engagement ${formatPercentage(h.avgEngagement)}`);
          }
        }

        if (trend.contentGaps.length > 0) {
          console.log(chalk.bold('\n  Content Gaps (opportunities):'));
          for (const gap of trend.contentGaps) {
            console.log(`    ${chalk.yellow('→')} ${gap}`);
          }
        }

        console.log('');
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── analyze thumbnails ──
  analyze
    .command('thumbnails')
    .description('Download and analyze video thumbnails with GPT-4o vision')
    .option('-l, --limit <number>', 'Max thumbnails to analyze', '10')
    .option('-m, --model <model>', 'OpenAI model to use', 'gpt-4o')
    .action(async (opts) => {
      const spinner = ora('Analyzing thumbnails...').start();
      try {
        const db = getDb();
        const videoRepo = new VideoRepository(db);
        const thumbRepo = new ThumbnailRepository(db);

        const apiKey = process.env.OPENAI_API_KEY;
        if (!apiKey) {
          spinner.fail(chalk.red('OPENAI_API_KEY required for vision analysis.'));
          process.exit(1);
        }

        const unanalyzed = thumbRepo.getUnanalyzed(parseInt(opts.limit));
        if (unanalyzed.length === 0) {
          spinner.info(`All thumbnails already analyzed. Total: ${chalk.green(String(thumbRepo.count()))}`);
          return;
        }

        const { downloadThumbnail, analyzeThumbnail } = await import('@tiktok-intel/analyzer');
        const dataDir = process.cwd();
        let done = 0;

        for (const videoId of unanalyzed) {
          const video = videoRepo.getById(videoId);
          if (!video) continue;

          spinner.text = `[${done + 1}/${unanalyzed.length}] Downloading thumbnail for ${videoId.slice(0, 10)}...`;
          const thumbPath = await downloadThumbnail(video, dataDir);
          if (!thumbPath) { done++; continue; }

          spinner.text = `[${done + 1}/${unanalyzed.length}] Analyzing with GPT-4o vision...`;
          const analysis = await analyzeThumbnail(video, thumbPath, { apiKey, model: opts.model });

          thumbRepo.upsert({
            videoId: analysis.videoId,
            thumbnailPath: analysis.thumbnailPath,
            hasText: analysis.hasText,
            textContent: analysis.textContent,
            hasFace: analysis.hasFace,
            faceCount: analysis.faceCount,
            hasProduct: analysis.hasProduct,
            productDescription: analysis.productDescription,
            visualStyle: analysis.visualStyle,
            colorPalette: analysis.colorPalette,
            compositionNotes: analysis.compositionNotes,
            attentionGrabScore: analysis.attentionGrabScore,
            adCreativeInsight: analysis.adCreativeInsight,
            model: analysis.model,
            analyzedAt: analysis.analyzedAt,
          });
          done++;
        }

        spinner.succeed(`Analyzed ${chalk.green(String(done))} thumbnails. Total: ${chalk.green(String(thumbRepo.count()))}`);

        // Show top results
        const top = thumbRepo.getTopByScore(3);
        if (top.length > 0) {
          console.log(chalk.bold('\nTop thumbnails by attention score:\n'));
          for (const t of top) {
            console.log(`  ${chalk.cyan(String(t.attentionGrabScore))}/10 | ${chalk.dim(t.visualStyle)} | ${t.hasFace ? 'Face' : 'No face'} | ${t.hasText ? 'Text' : 'No text'}`);
            console.log(`    ${chalk.yellow(t.adCreativeInsight)}\n`);
          }
        }
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });
}

function printVideoAnalysis(analysis: any): void {
  console.log(chalk.bold(`\nVideo Analysis: ${analysis.videoId}\n`));
  console.log(`  Hook: ${chalk.cyan(analysis.hook.type)} (${analysis.hook.effectiveness}/10)`);
  console.log(`    "${chalk.dim(analysis.hook.text)}"`);
  console.log(`  Format: ${chalk.cyan(analysis.structure.format)} | Pacing: ${analysis.structure.pacing}`);
  console.log(`  CTA: ${chalk.cyan(analysis.structure.ctaType)} (${analysis.structure.ctaPlacement})`);
  console.log(`  Tone: ${analysis.contentSignals.emotionalTone.join(', ')}`);
  console.log(`  Target: ${analysis.contentSignals.targetDemographic}`);
  console.log(`  Product: ${analysis.contentSignals.productIntegration}`);
  console.log(`  Engagement: ${colorTier(analysis.engagement.tier)}`);
  console.log(`    Likes/view: ${formatPercentage(analysis.engagement.likesPerView)}`);
  console.log(`    Shares/view: ${formatPercentage(analysis.engagement.sharesPerView)}`);
  console.log(`    Comments/view: ${formatPercentage(analysis.engagement.commentsPerView)}`);

  // v1.1 fields
  if (analysis.adSignals) {
    const ad = analysis.adSignals;
    const adLabel = ad.isLikelyAd ? chalk.red('PAID AD') : chalk.green('ORGANIC');
    console.log(`  Ad Signal: ${adLabel} (${chalk.dim(ad.adFormat)})`);
    if (ad.adIndicators?.length > 0) {
      console.log(`    Indicators: ${chalk.dim(ad.adIndicators.join(', '))}`);
    }
  }
  if (analysis.viralityFactors) {
    const vf = analysis.viralityFactors;
    console.log(`  Virality Driver: ${chalk.cyan(vf.primaryDriver)}`);
    console.log(`  Replicability: ${chalk.cyan(String(vf.replicabilityScore))}/10`);
    console.log(`  Key Takeaway: ${chalk.yellow(vf.keyTakeaway)}`);
  }
  console.log('');
}

function colorTier(tier: string): string {
  switch (tier) {
    case 'viral': return chalk.magenta.bold(tier);
    case 'strong': return chalk.green(tier);
    case 'average': return chalk.yellow(tier);
    default: return chalk.red(tier);
  }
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
