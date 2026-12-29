#!/usr/bin/env node

import { Command } from 'commander';
import inquirer from 'inquirer';
import chalk from 'chalk';
import ora from 'ora';
import { execSync } from 'child_process';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const OUTPUT_DIR = path.join(__dirname, '..', 'transcripts');

if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}

function extractVideoId(input) {
  const patterns = [
    /(?:v=|\/v\/|youtu\.be\/|\/embed\/)([a-zA-Z0-9_-]{11})/,
    /^([a-zA-Z0-9_-]{11})$/
  ];
  for (const p of patterns) {
    const match = input.match(p);
    if (match) return match[1];
  }
  return null;
}

function fetchTranscript(videoId) {
  const pyScript = path.join(__dirname, '..', 'lib', 'fetch_transcript.py');
  const result = execSync(`python3 "${pyScript}" "${videoId}"`, {
    encoding: 'utf-8',
    timeout: 30000
  });
  return JSON.parse(result);
}

function fetchVideoMeta(videoId) {
  try {
    const result = execSync(
      `yt-dlp --dump-json --no-download "https://www.youtube.com/watch?v=${videoId}" 2>/dev/null`,
      { encoding: 'utf-8', timeout: 30000 }
    );
    const data = JSON.parse(result);
    return {
      title: data.title || 'Unknown',
      channel: data.channel || data.uploader || 'Unknown',
      duration: data.duration || 0,
      views: data.view_count || 0,
      upload_date: data.upload_date || '',
      description: (data.description || '').slice(0, 500)
    };
  } catch {
    return { title: 'Unknown', channel: 'Unknown', duration: 0, views: 0, upload_date: '', description: '' };
  }
}

function formatDuration(seconds) {
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${m}m ${s}s`;
}

function generateAnalysis(meta, entries) {
  const fullText = entries.map(e => e.text).join(' ');
  const wordCount = fullText.split(/\s+/).length;
  const totalDuration = meta.duration || entries[entries.length - 1]?.start + entries[entries.length - 1]?.duration || 0;

  // Extract key topics by finding frequently mentioned multi-word phrases
  const words = fullText.toLowerCase().split(/\s+/);
  const freq = {};
  for (const w of words) {
    if (w.length > 4) freq[w] = (freq[w] || 0) + 1;
  }
  const topWords = Object.entries(freq)
    .sort((a, b) => b[1] - a[1])
    .slice(0, 20)
    .map(([word, count]) => `${word} (${count})`);

  // Create timestamped segments (every ~2 min)
  const segmentSize = 120;
  const segments = [];
  let currentSegment = { start: 0, texts: [] };
  for (const entry of entries) {
    if (entry.start - currentSegment.start > segmentSize && currentSegment.texts.length > 0) {
      segments.push(currentSegment);
      currentSegment = { start: entry.start, texts: [] };
    }
    currentSegment.texts.push(entry.text);
  }
  if (currentSegment.texts.length > 0) segments.push(currentSegment);

  return {
    meta,
    stats: {
      wordCount,
      totalDuration: formatDuration(Math.round(totalDuration)),
      entryCount: entries.length,
      wordsPerMinute: Math.round(wordCount / (totalDuration / 60))
    },
    topWords,
    segments: segments.map(s => ({
      timestamp: formatDuration(Math.round(s.start)),
      preview: s.texts.join(' ').slice(0, 200) + '...'
    })),
    fullTranscript: fullText
  };
}

function saveOutput(videoId, analysis) {
  const safeTitle = analysis.meta.title.replace(/[^a-zA-Z0-9_-]/g, '_').slice(0, 60);
  const baseName = `${safeTitle}_${videoId}`;

  // Save full transcript
  const transcriptPath = path.join(OUTPUT_DIR, `${baseName}_transcript.txt`);
  fs.writeFileSync(transcriptPath, analysis.fullTranscript);

  // Save analysis
  const analysisPath = path.join(OUTPUT_DIR, `${baseName}_analysis.json`);
  const { fullTranscript, ...analysisWithoutFull } = analysis;
  fs.writeFileSync(analysisPath, JSON.stringify(analysisWithoutFull, null, 2));

  // Save human-readable report
  const reportPath = path.join(OUTPUT_DIR, `${baseName}_report.md`);
  const report = `# Video Analysis: ${analysis.meta.title}

**Channel:** ${analysis.meta.channel}
**Duration:** ${analysis.stats.totalDuration}
**Views:** ${analysis.meta.views.toLocaleString()}
**Words:** ${analysis.stats.wordCount.toLocaleString()} (~${analysis.stats.wordsPerMinute} WPM)
**Transcript Entries:** ${analysis.stats.entryCount}

## Description
${analysis.meta.description}

## Top Keywords
${analysis.topWords.map(w => `- ${w}`).join('\n')}

## Timestamped Segments
${analysis.segments.map(s => `### [${s.timestamp}]\n${s.preview}\n`).join('\n')}

## Full Transcript
${analysis.fullTranscript}
`;
  fs.writeFileSync(reportPath, report);

  return { transcriptPath, analysisPath, reportPath };
}

// ── CLI Commands ──

const program = new Command();

program
  .name('yta')
  .description('YouTube Transcript Analyzer - Download and analyze video transcripts')
  .version('1.0.0');

program
  .command('analyze [url]')
  .description('Download transcript and analyze a YouTube video')
  .option('-o, --output-only', 'Save files without printing to console')
  .action(async (url, opts) => {
    let videoUrl = url;
    if (!videoUrl) {
      const answer = await inquirer.prompt([{
        type: 'input',
        name: 'url',
        message: 'Enter YouTube URL or video ID:'
      }]);
      videoUrl = answer.url;
    }

    const videoId = extractVideoId(videoUrl);
    if (!videoId) {
      console.error(chalk.red('Invalid YouTube URL or video ID'));
      process.exit(1);
    }

    console.log(chalk.cyan(`\nAnalyzing video: ${videoId}\n`));

    const spinner = ora('Fetching video metadata...').start();
    const meta = fetchVideoMeta(videoId);
    spinner.succeed(`Video: ${chalk.bold(meta.title)} by ${meta.channel}`);

    const spinner2 = ora('Downloading transcript...').start();
    let entries;
    try {
      entries = fetchTranscript(videoId);
      spinner2.succeed(`Transcript downloaded (${entries.length} entries)`);
    } catch (err) {
      spinner2.fail('Failed to download transcript');
      console.error(chalk.red(err.message));
      process.exit(1);
    }

    const spinner3 = ora('Analyzing content...').start();
    const analysis = generateAnalysis(meta, entries);
    spinner3.succeed('Analysis complete');

    const paths = saveOutput(videoId, analysis);

    console.log(chalk.green('\nFiles saved:'));
    console.log(`  Transcript: ${chalk.dim(paths.transcriptPath)}`);
    console.log(`  Analysis:   ${chalk.dim(paths.analysisPath)}`);
    console.log(`  Report:     ${chalk.dim(paths.reportPath)}`);

    if (!opts.outputOnly) {
      console.log(chalk.cyan('\n── Summary ──'));
      console.log(`Duration:    ${analysis.stats.totalDuration}`);
      console.log(`Word count:  ${analysis.stats.wordCount}`);
      console.log(`Speech rate: ~${analysis.stats.wordsPerMinute} WPM`);
      console.log(chalk.cyan('\n── Top Keywords ──'));
      analysis.topWords.slice(0, 10).forEach(w => console.log(`  ${w}`));
      console.log(chalk.cyan('\n── Segments ──'));
      analysis.segments.forEach(s => {
        console.log(chalk.yellow(`\n[${s.timestamp}]`));
        console.log(`  ${s.preview.slice(0, 150)}...`);
      });
    }
  });

program
  .command('transcript [url]')
  .description('Download and print raw transcript')
  .option('-s, --save', 'Also save to file')
  .action(async (url, opts) => {
    let videoUrl = url;
    if (!videoUrl) {
      const answer = await inquirer.prompt([{
        type: 'input',
        name: 'url',
        message: 'Enter YouTube URL or video ID:'
      }]);
      videoUrl = answer.url;
    }

    const videoId = extractVideoId(videoUrl);
    if (!videoId) {
      console.error(chalk.red('Invalid YouTube URL or video ID'));
      process.exit(1);
    }

    const spinner = ora('Downloading transcript...').start();
    try {
      const entries = fetchTranscript(videoId);
      spinner.succeed(`Downloaded ${entries.length} entries`);

      const fullText = entries.map(e => e.text).join(' ');
      console.log('\n' + fullText);

      if (opts.save) {
        const filePath = path.join(OUTPUT_DIR, `${videoId}_transcript.txt`);
        fs.writeFileSync(filePath, fullText);
        console.log(chalk.green(`\nSaved to: ${filePath}`));
      }
    } catch (err) {
      spinner.fail('Failed to download transcript');
      console.error(chalk.red(err.message));
      process.exit(1);
    }
  });

program
  .command('batch')
  .description('Analyze multiple videos interactively')
  .action(async () => {
    console.log(chalk.cyan('Batch mode - enter URLs one per line, empty line to finish:\n'));
    const urls = [];

    const collectUrls = async () => {
      while (true) {
        const { url } = await inquirer.prompt([{
          type: 'input',
          name: 'url',
          message: `URL #${urls.length + 1} (empty to start):`,
        }]);
        if (!url) break;
        urls.push(url);
      }
    };

    await collectUrls();

    if (urls.length === 0) {
      console.log(chalk.yellow('No URLs provided.'));
      return;
    }

    console.log(chalk.cyan(`\nProcessing ${urls.length} videos...\n`));

    for (const url of urls) {
      const videoId = extractVideoId(url);
      if (!videoId) {
        console.log(chalk.red(`Skipping invalid URL: ${url}`));
        continue;
      }

      try {
        const meta = fetchVideoMeta(videoId);
        const entries = fetchTranscript(videoId);
        const analysis = generateAnalysis(meta, entries);
        const paths = saveOutput(videoId, analysis);
        console.log(chalk.green(`  ${meta.title} → ${paths.reportPath}`));
      } catch (err) {
        console.log(chalk.red(`  Failed: ${url} - ${err.message}`));
      }
    }

    console.log(chalk.cyan('\nBatch processing complete.'));
  });

program
  .command('interactive')
  .description('Start interactive analysis session')
  .action(async () => {
    console.log(chalk.cyan.bold('\n  YouTube Transcript Analyzer - Interactive Mode\n'));

    while (true) {
      const { action } = await inquirer.prompt([{
        type: 'list',
        name: 'action',
        message: 'What would you like to do?',
        choices: [
          { name: 'Analyze a video', value: 'analyze' },
          { name: 'Download transcript only', value: 'transcript' },
          { name: 'Batch analyze multiple videos', value: 'batch' },
          { name: 'List saved analyses', value: 'list' },
          { name: 'Exit', value: 'exit' }
        ]
      }]);

      if (action === 'exit') {
        console.log(chalk.dim('Goodbye!'));
        break;
      }

      if (action === 'list') {
        const files = fs.readdirSync(OUTPUT_DIR).filter(f => f.endsWith('_report.md'));
        if (files.length === 0) {
          console.log(chalk.yellow('No saved analyses yet.'));
        } else {
          console.log(chalk.cyan('\nSaved analyses:'));
          files.forEach(f => console.log(`  ${chalk.dim(f)}`));
        }
        console.log('');
        continue;
      }

      // Re-dispatch to other commands
      if (action === 'analyze') {
        await program.commands.find(c => c.name() === 'analyze').parseAsync(['node', 'yta', 'analyze']);
      } else if (action === 'transcript') {
        await program.commands.find(c => c.name() === 'transcript').parseAsync(['node', 'yta', 'transcript']);
      } else if (action === 'batch') {
        await program.commands.find(c => c.name() === 'batch').parseAsync(['node', 'yta', 'batch']);
      }
      console.log('');
    }
  });

// If a bare URL/video ID is passed (no subcommand), treat as `analyze <url>`
const firstArg = process.argv[2];
if (process.argv.length <= 2) {
  // No args → interactive mode
  program.commands.find(c => c.name() === 'interactive').parseAsync(process.argv);
} else if (firstArg && !firstArg.startsWith('-') && !['analyze', 'transcript', 'batch', 'interactive', 'help'].includes(firstArg)) {
  // Bare URL passed → run analyze
  process.argv.splice(2, 0, 'analyze');
  program.parse();
} else {
  program.parse();
}
