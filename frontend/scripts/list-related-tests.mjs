// Discover transitive Vitest importers without running test bodies.
import { createVitest } from 'vitest/node';
import { mkdir, writeFile } from 'node:fs/promises';
import path from 'node:path';

const [output, ...inputs] = process.argv.slice(2);
if (!output || !inputs.length) throw new Error('Output and changed sources are required');
// Snapshot mode runs only in an empty temporary directory. Emit import
// edges, never checkout configuration, plugins, test bodies or expressions.
const snapshot = inputs[0] === '--snapshot';
const uncertain = new Set();
const direct = {};
if (snapshot) {
  inputs.shift();
  const { default: ts } = await import('typescript');
  const { readdirSync } = await import('node:fs');
  if (readdirSync('.').length) throw new Error('Expected empty snapshot');
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const files = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  const host = {
    fileExists: name => Object.hasOwn(files, name),
    readFile: name => files[name],
  };
  const options = { moduleResolution: ts.ModuleResolutionKind.Bundler, allowJs: true };
  for (const [file, source] of Object.entries(files)) {
    if (!/^src\/[\w./-]+$/.test(file) || file.split('/').includes('..')) {
      uncertain.add(file);
      continue;
    }
    const edges = [];
    direct[file] = [];
    for (const { fileName } of ts.preProcessFile(source, true, true).importedFiles) {
      const target = fileName.replace(/^@\//, 'src/');
      if (!target.startsWith('.') && !fileName.startsWith('@/')) continue;
      const resolved = path.normalize(fileName.startsWith('@/') ? target : path.join(path.dirname(file), target));
      if (!resolved.startsWith('src/') || !/^[\w./-]+$/.test(resolved)) {
        if (inputs.includes(file)) uncertain.add(file);
        continue;
      }
      const match = ts.resolveModuleName('./' + resolved, 'entry.ts', options, host)
        .resolvedModule?.resolvedFileName;
      if (!match) {
        if (inputs.includes(file) && !/\.(css|svg|png)$/.test(resolved)) uncertain.add(file);
        continue;
      }
      if (inputs.includes(match)) direct[file].push(match);
      edges.push('import ' + JSON.stringify('/' + match));
    }
    if (/\b(?:import|require)\b/.test(source)) {
      const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest);
      function visit(node) {
        if (ts.isCallExpression(node)) {
          const callee = node.expression;
          const dynamic = callee.kind === ts.SyntaxKind.ImportKeyword ||
            (ts.isIdentifier(callee) && callee.text === 'require' && inputs.includes(file));
          if (dynamic && (!node.arguments.length || !ts.isStringLiteralLike(node.arguments[0]))) {
            uncertain.add(file);
          }
          if (ts.isPropertyAccessExpression(callee) && callee.name.text === 'glob' &&
              ts.isMetaProperty(callee.expression)) uncertain.add(file);
        }
        ts.forEachChild(node, visit);
      }
      visit(tree);
    }
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, edges.join('\n') + '\nexport {};');
  }
}
const vitest = await createVitest('test', {
  ...(snapshot ? { config: false } : {}),
  watch: false,
  run: true,
  related: inputs.map((input) => path.resolve(input)),
});
try {
  const tests = new Set();
  const uncovered = [];
  const byInput = {};
  for (const input of inputs) {
    vitest.config.related = [path.resolve(input)];
    const specifications = await vitest.getRelevantTestSpecifications();
    if (snapshot) byInput[input] = specifications.map(s => s.moduleId).sort();
    if (!specifications.length) uncovered.push(input);
    for (const spec of specifications) tests.add(spec.moduleId);
  }
  const result = { tests: [...tests].sort(), uncovered };
  if (snapshot) Object.assign(result, { byInput, direct, uncertain: [...uncertain] });
  await writeFile(output, JSON.stringify(result) + '\n');
} finally {
  await vitest.close();
}
