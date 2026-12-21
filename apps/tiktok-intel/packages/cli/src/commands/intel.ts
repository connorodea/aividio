import { Command } from 'commander';
import chalk from 'chalk';
import ora from 'ora';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository, AnalysisRepository, EmbeddingRepository, ScoringRepository } from '@tiktok-intel/db';
import { formatNumber, formatPercentage } from '@tiktok-intel/shared';

export function registerIntelCommands(program: Command): void {
  const intel = program
    .command('intel')
    .description('Intelligence layer: scoring, embeddings, semantic search, creative formulas');

  // ── intel score ──
  intel
    .command('score')
    .description('Build/rebuild the statistical scoring matrix from all analyzed data')
    .option('--min-samples <n>', 'Minimum sample size per combination', '2')
    .action(async (opts) => {
      const spinner = ora('Computing scoring matrix...').start();
      try {
        const db = getDb();
        const videoRepo = new VideoRepository(db);
        const analysisRepo = new AnalysisRepository(db);
        const scoringRepo = new ScoringRepository(db);

        const videos = videoRepo.getTop('views', 10000);
        const analysisMap = analysisRepo.getForVideos(videos.map(v => v.id));

        if (analysisMap.size < 3) {
          spinner.fail(chalk.red(`Only ${analysisMap.size} analyzed videos. Need at least 3. Run 'tiktok-intel analyze batch' first.`));
          process.exit(1);
        }

        const { computeScoringMatrix, computeCorrelations, generateFormulas } = await import('@tiktok-intel/analyzer');

        // Compute scoring matrix
        spinner.text = `Computing scores from ${analysisMap.size} analyzed videos...`;
        const matrix = computeScoringMatrix(videos, analysisMap, { minSampleSize: parseInt(opts.minSamples) });
        scoringRepo.replaceCache(matrix);

        // Compute global average for formula generation
        const globalAvg = matrix.length > 0
          ? matrix.reduce((s, r) => s + r.avgEngagementScore, 0) / matrix.length
          : 0;

        // Generate formulas
        const formulas = generateFormulas(matrix, globalAvg);
        scoringRepo.replaceFormulas(formulas);

        // Compute correlations
        const correlations = computeCorrelations(videos, analysisMap);

        spinner.succeed(`Scoring complete: ${chalk.green(String(matrix.length))} attribute combos, ${chalk.green(String(formulas.length))} formulas`);

        // Print top formulas
        if (formulas.length > 0) {
          console.log(chalk.bold('\nTop Creative Formulas:\n'));
          for (let i = 0; i < Math.min(formulas.length, 5); i++) {
            const f = formulas[i];
            console.log(`  ${chalk.bold(`${i + 1}.`)} ${chalk.cyan(f.formula)}`);
            console.log(`     ${chalk.green(`${f.engagementMultiplier}x`)} avg engagement | ${f.sampleCount} videos | ${Math.round(f.confidence * 100)}% confidence | ${Math.round(f.viralRate * 100)}% viral`);
          }
        }

        // Print top correlations
        if (correlations.length > 0) {
          console.log(chalk.bold('\nStrongest Engagement Predictors:\n'));
          for (const c of correlations.slice(0, 8)) {
            const sign = c.engagementImpact > 0 ? chalk.green('+') : chalk.red('');
            const pct = (c.engagementImpact * 100).toFixed(0);
            console.log(`  ${c.attribute}=${chalk.cyan(c.value)}: ${sign}${pct}% vs avg (${c.sampleCount} samples)`);
          }
        }

        console.log('');
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── intel formula ──
  intel
    .command('formula')
    .description('Show top-performing creative formulas')
    .option('-n, --top <number>', 'Number of formulas', '10')
    .option('--min-confidence <number>', 'Minimum confidence (0-1)', '0.3')
    .action((opts) => {
      try {
        const db = getDb();
        const scoringRepo = new ScoringRepository(db);
        const formulas = scoringRepo.getTopFormulas(parseInt(opts.top), parseFloat(opts.minConfidence));

        if (formulas.length === 0) {
          console.log(chalk.yellow('\nNo formulas computed yet. Run `tiktok-intel intel score` first.\n'));
          return;
        }

        console.log(chalk.bold(`\nTop ${formulas.length} Creative Formulas:\n`));
        for (let i = 0; i < formulas.length; i++) {
          const f = formulas[i];
          console.log(`  ${chalk.bold(`${i + 1}.`)} ${chalk.cyan(f.formula)}`);
          console.log(`     ${chalk.green(`${f.engagementMultiplier}x`)} engagement | ${f.sampleCount} videos | ${Math.round(f.confidence * 100)}% conf | ${Math.round(f.viralRate * 100)}% viral`);
          if (f.pacing) console.log(`     Pacing: ${f.pacing} | CTA: ${f.ctaType || 'any'}`);
          console.log('');
        }
      } catch (err: any) {
        console.error(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── intel embed ──
  intel
    .command('embed')
    .description('Generate vector embeddings for all analyzed videos')
    .option('-l, --limit <number>', 'Max videos to embed', '100')
    .action(async (opts) => {
      const spinner = ora('Generating embeddings...').start();
      try {
        const db = getDb();
        const embeddingRepo = new EmbeddingRepository(db);
        const videoRepo = new VideoRepository(db);
        const analysisRepo = new AnalysisRepository(db);

        const apiKey = process.env.OPENAI_API_KEY;
        if (!apiKey) {
          spinner.fail(chalk.red('OPENAI_API_KEY required for embeddings.'));
          process.exit(1);
        }

        // Find videos that need embedding
        const unembedded = embeddingRepo.getUnembedded('combined', parseInt(opts.limit));
        if (unembedded.length === 0) {
          spinner.info('All videos already have embeddings.');
          console.log(`  Total embeddings: ${chalk.green(String(embeddingRepo.count()))}`);
          return;
        }

        const { buildEmbeddingText, embedTexts, embeddingToBuffer } = await import('@tiktok-intel/analyzer');

        // Build texts
        const textsToEmbed: Array<{ videoId: string; text: string }> = [];
        for (const videoId of unembedded) {
          const video = videoRepo.getById(videoId);
          if (!video) continue;
          const analysis = analysisRepo.getForVideo(videoId);
          const text = buildEmbeddingText(video, analysis || undefined);
          textsToEmbed.push({ videoId, text });
        }

        spinner.text = `Embedding ${textsToEmbed.length} videos...`;

        // Batch embed
        const embeddings = await embedTexts(
          textsToEmbed.map(t => t.text),
          { apiKey }
        );

        // Save
        for (let i = 0; i < textsToEmbed.length; i++) {
          const buf = embeddingToBuffer(embeddings[i]);
          embeddingRepo.upsert(
            textsToEmbed[i].videoId,
            'combined',
            textsToEmbed[i].text,
            buf,
            'text-embedding-3-small',
            1536
          );
        }

        spinner.succeed(`Embedded ${chalk.green(String(textsToEmbed.length))} videos. Total: ${chalk.green(String(embeddingRepo.count()))}`);
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── intel search <query> ──
  intel
    .command('search <query>')
    .description('Semantic search for videos matching a natural language query')
    .option('-n, --top <number>', 'Number of results', '10')
    .option('--min-similarity <number>', 'Minimum similarity (0-1)', '0.2')
    .action(async (query: string, opts) => {
      const spinner = ora(`Searching: "${query}"...`).start();
      try {
        const db = getDb();
        const embeddingRepo = new EmbeddingRepository(db);
        const videoRepo = new VideoRepository(db);
        const analysisRepo = new AnalysisRepository(db);

        const apiKey = process.env.OPENAI_API_KEY;
        if (!apiKey) {
          spinner.fail(chalk.red('OPENAI_API_KEY required for semantic search.'));
          process.exit(1);
        }

        const allEmbeddings = embeddingRepo.getAll('combined');
        if (allEmbeddings.length === 0) {
          spinner.fail(chalk.red('No embeddings found. Run `tiktok-intel intel embed` first.'));
          process.exit(1);
        }

        const { embedText, searchSimilar } = await import('@tiktok-intel/analyzer');

        spinner.text = 'Computing query embedding...';
        const queryEmbedding = await embedText(query, { apiKey });

        const results = searchSimilar(
          queryEmbedding,
          allEmbeddings,
          parseInt(opts.top),
          parseFloat(opts.minSimilarity)
        );

        spinner.succeed(`Found ${chalk.green(String(results.length))} matches for "${query}"\n`);

        for (let i = 0; i < results.length; i++) {
          const r = results[i];
          const video = videoRepo.getById(r.videoId);
          const analysis = analysisRepo.getForVideo(r.videoId);

          const similarity = chalk.cyan(`${Math.round(r.similarity * 100)}%`);
          const views = video ? formatNumber(video.views) : '?';
          const author = video?.author?.username ? `@${chalk.cyan(video.author.username)}` : '';
          const desc = video?.description?.slice(0, 70) || r.sourceText.slice(0, 70);

          console.log(`  ${chalk.bold(`${i + 1}.`)} ${similarity} match | ${views} views ${author}`);
          console.log(`     ${chalk.dim(desc)}`);
          if (analysis) {
            console.log(`     Hook: ${chalk.cyan(analysis.hook.type)} | Format: ${chalk.cyan(analysis.structure.format)} | ${analysis.engagement.tier}`);
          }
          console.log('');
        }
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });
}
