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
const unresolved = new Set();
const externalAssets = new Set();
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
    const references = new Set();
    const calls = [];
    const loaders = new Set(['require', 'importActual', 'importMock']);
    const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest);
    function reference(arg) {
      if (arg && ts.isStringLiteralLike(arg)) references.add(arg.text);
      else unresolved.add(file);
    }
    function visit(node) {
      if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) {
        if (node.moduleSpecifier) reference(node.moduleSpecifier);
      } else if (ts.isExternalModuleReference(node)) {
        reference(node.expression);
      } else if (ts.isBindingElement(node) || ts.isImportSpecifier(node)) {
        if (loaders.has(node.propertyName?.text) && ts.isIdentifier(node.name)) loaders.add(node.name.text);
      } else if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) {
        if (loaders.has(loaderName(node.initializer))) loaders.add(node.name.text);
      } else if (ts.isCallExpression(node)) {
        calls.push(node);
      }
      ts.forEachChild(node, visit);
    }
    function loaderName(expr) {
      if (ts.isIdentifier(expr)) return expr.text;
      if (ts.isPropertyAccessExpression(expr)) return expr.name.text;
      if (ts.isElementAccessExpression(expr) && ts.isStringLiteralLike(expr.argumentExpression)) {
        return expr.argumentExpression.text;
      }
    }
    visit(tree);
    // Resolve aliases after visiting declarations, including inside later imports.
    for (const { expression: callee, arguments: args } of calls) {
      if (callee.kind === ts.SyntaxKind.ImportKeyword || loaders.has(loaderName(callee))) {
        reference(args[0]);
      }
      if (ts.isPropertyAccessExpression(callee) && callee.name.text === 'glob' &&
          ts.isMetaProperty(callee.expression)) unresolved.add(file);
    }
    for (const fileName of references) {
      const target = fileName.replace(/^@\//, 'src/');
      if (!target.startsWith('.') && !fileName.startsWith('@/')) continue;
      const resolved = path.normalize(fileName.startsWith('@/') ? target : path.join(path.dirname(file), target));
      // Literal data/assets are outside the snapshot's JS/TS module set.
      if (/\.(css|svg|png|json)$/.test(resolved)) {
        if (resolved.startsWith('../backend/')) externalAssets.add(resolved.slice(3));
        continue;
      }
      if (!resolved.startsWith('src/') || !/^[\w./-]+$/.test(resolved)) {
        unresolved.add(file);
        continue;
      }
      const match = ts.resolveModuleName('./' + resolved, 'entry.ts', options, host)
        .resolvedModule?.resolvedFileName;
      if (!match) {
        unresolved.add(file);
        continue;
      }
      if (inputs.includes(match)) direct[file].push(match);
      edges.push('import ' + JSON.stringify('/' + match));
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
  // Ask the same Vitest graph whether an unknown edge can affect a test.
  // Unreferenced helpers must not widen unrelated changes.
  for (const file of unresolved) {
    vitest.config.related = [path.resolve(file)];
    if (inputs.includes(file) || (await vitest.getRelevantTestSpecifications()).length) {
      uncertain.add(file);
    }
  }
  const result = { tests: [...tests].sort(), uncovered };
  if (snapshot) Object.assign(result, { byInput, direct, uncertain: [...uncertain], externalAssets: [...externalAssets] });
  await writeFile(output, JSON.stringify(result) + '\n');
} finally {
  await vitest.close();
}
