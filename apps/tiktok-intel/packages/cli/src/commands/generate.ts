import { Command } from 'commander';
import chalk from 'chalk';
import ora from 'ora';
import { getDb } from '@tiktok-intel/db';
import { VideoRepository, AnalysisRepository, CreativeRepository, EmbeddingRepository, ScoringRepository } from '@tiktok-intel/db';

export function registerGenerateCommands(program: Command): void {
  const generate = program
    .command('generate')
    .description('Generate creative briefs and ad scripts from analyzed data');

  // ── generate brief ──
  generate
    .command('brief')
    .description('Generate a creative brief for a niche + product')
    .requiredOption('--niche <niche>', 'Target niche or hashtag')
    .requiredOption('--product <description>', 'Your product/service description')
    .option('-m, --model <model>', 'OpenAI model to use', 'gpt-4o')
    .option('--intel', 'Use intelligence layer for data-backed brief generation', false)
    .option('-f, --format <type>', 'Output format: default, json, adpilot', 'default')
    .option('--save', 'Save the brief to the database', true)
    .action(async (opts) => {
      const spinner = ora(`Generating creative brief for "${opts.niche}"...`).start();
      try {
        const db = getDb();
        const videoRepo = new VideoRepository(db);
        const analysisRepo = new AnalysisRepository(db);
        const creativeRepo = new CreativeRepository(db);

        // Get analyzed videos for this niche
        const videos = videoRepo.findByHashtag(opts.niche, 50);
        if (videos.length < 3) {
          spinner.fail(
            chalk.red(`Need at least 3 videos for "${opts.niche}". Scrape and analyze more data first.`)
          );
          process.exit(1);
        }

        const existingAnalyses = analysisRepo.getForVideos(videos.map((v) => v.id));
        let brief;

        if (opts.intel) {
          // Intelligence-powered brief
          spinner.text = `Querying intelligence layer...`;
          const { queryIntelligence, generateIntelligentBrief } = await import('@tiktok-intel/analyzer');

          const embeddingRepo = new EmbeddingRepository(db);
          const scoringRepo = new ScoringRepository(db);

          const intelligence = await queryIntelligence({
            getTopFormulas: (n, c) => scoringRepo.getTopFormulas(n, c),
            getAllEmbeddings: (t) => embeddingRepo.getAll(t),
            getVideoById: (id) => videoRepo.getById(id),
            getAnalysisForVideo: (id) => analysisRepo.getForVideo(id),
          }, {
            apiKey: process.env.OPENAI_API_KEY!,
            niche: opts.niche,
            product: opts.product,
          });

          spinner.text = `Generating data-backed brief (${intelligence.topFormulas.length} formulas, ${intelligence.relevantExamples.length} examples)...`;

          brief = await generateIntelligentBrief(videos, existingAnalyses, {
            niche: opts.niche,
            product: opts.product,
            model: opts.model,
            apiKey: process.env.OPENAI_API_KEY!,
            intelligence,
          });
        } else {
          spinner.text = `Generating brief from ${videos.length} videos (${existingAnalyses.size} analyzed)...`;
          const { generateBrief } = await import('@tiktok-intel/analyzer');
          brief = await generateBrief(videos, existingAnalyses, {
            niche: opts.niche,
            product: opts.product,
            model: opts.model,
            apiKey: process.env.OPENAI_API_KEY!,
          });
        }

        if (opts.save) {
          const id = creativeRepo.save(brief);
          spinner.succeed(`Creative brief generated and saved (ID: ${chalk.cyan(String(id))}).`);
        } else {
          spinner.succeed('Creative brief generated.');
        }

        // Output based on format
        if (opts.format === 'json') {
          console.log(JSON.stringify(brief, null, 2));
        } else if (opts.format === 'adpilot') {
          // AdPilot-compatible campaign config
          const adpilotConfig = {
            campaign: {
              name: `TikTok-Intel: ${opts.niche} — ${new Date().toISOString().split('T')[0]}`,
              objective: 'CONVERSIONS',
              status: 'PAUSED',
            },
            adSet: {
              name: `${opts.niche} — ${brief.hook.type} hook`,
              targeting: {
                interests: brief.hashtags.niche,
                age_min: 18,
                age_max: 44,
              },
            },
            creative: {
              name: `${brief.hook.type}_${brief.body.length}scenes_${brief.totalDurationSeconds}s`,
              body: brief.hook.script,
              title: brief.body[0]?.textOverlay || brief.hook.script.slice(0, 40),
              call_to_action: brief.cta.type === 'app_download' ? 'INSTALL_MOBILE_APP'
                : brief.cta.type === 'direct_url' ? 'LEARN_MORE'
                : brief.cta.type === 'link_in_bio' ? 'LEARN_MORE'
                : 'LEARN_MORE',
              link_description: brief.cta.script,
            },
            brief,
            metadata: {
              source: 'tiktok-intel',
              prompt_version: brief.promptVersion,
              niche: opts.niche,
              product: opts.product,
              generated_at: brief.createdAt,
            },
          };
          console.log(JSON.stringify(adpilotConfig, null, 2));
        } else {
          // Default pretty print
          console.log(chalk.bold(`\n${'='.repeat(60)}`));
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
          console.log(`  Script: "${brief.cta.script}"`);
          console.log(`  Placement: ${brief.cta.placement}\n`);

          console.log(chalk.bold('MUSIC:'));
          console.log(`  ${brief.music.recommendation}`);
          console.log(`  ${chalk.dim(brief.music.reasoning)}\n`);

          console.log(chalk.bold('HASHTAGS:'));
          console.log(`  Trending: ${brief.hashtags.trending.map(h => chalk.blue(`#${h}`)).join(' ')}`);
          console.log(`  Niche:    ${brief.hashtags.niche.map(h => chalk.green(`#${h}`)).join(' ')}`);
          if (brief.hashtags.branded.length > 0) {
            console.log(`  Branded:  ${brief.hashtags.branded.map(h => chalk.magenta(`#${h}`)).join(' ')}`);
          }

          console.log(chalk.bold('\nA/B VARIANT:'));
          console.log(`  Change: ${brief.abVariant.change}`);
          console.log(`  Why: ${chalk.dim(brief.abVariant.reasoning)}\n`);

          console.log(`Total duration: ${chalk.cyan(String(brief.totalDurationSeconds))}s`);
          console.log(chalk.bold(`\n${'='.repeat(60)}\n`));
        }
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });

  // ── generate hooks ──
  generate
    .command('hooks')
    .description('Generate hook variations for a niche')
    .requiredOption('--niche <niche>', 'Target niche or hashtag')
    .option('-c, --count <number>', 'Number of hooks to generate', '10')
    .option('-m, --model <model>', 'OpenAI model to use', 'gpt-4o')
    .action(async (opts) => {
      const spinner = ora(`Generating ${opts.count} hook ideas for "${opts.niche}"...`).start();
      try {
        const db = getDb();
        const videoRepo = new VideoRepository(db);
        const videos = videoRepo.findByHashtag(opts.niche, 50);

        const { generateHooks } = await import('@tiktok-intel/analyzer');
        const hooks = await generateHooks(videos, {
          niche: opts.niche,
          count: parseInt(opts.count),
          model: opts.model,
          apiKey: process.env.OPENAI_API_KEY!,
        });

        spinner.succeed(`Generated ${hooks.length} hooks.\n`);

        for (let i = 0; i < hooks.length; i++) {
          const h = hooks[i];
          console.log(`  ${chalk.bold(`${i + 1}.`)} [${chalk.cyan(h.type)}] "${h.script}"`);
          console.log(`     ${chalk.dim(h.reasoning)}\n`);
        }
      } catch (err: any) {
        spinner.fail(chalk.red(err.message));
        process.exit(1);
      }
    });
}
