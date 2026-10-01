// A small syntax index, not a TypeScript call-graph proof.
const ts = require('/Users/peter/code/task-world/ui/node_modules/typescript');
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const root = process.cwd();
const out = path.join(root, 'docs/reviews/architecture-recovery-2026-10-01/analysis');
const files = [];
function walk(dir) {
  for (const item of fs.readdirSync(dir, {withFileTypes: true})) {
    const p = path.join(dir, item.name);
    if (item.isDirectory()) walk(p);
    else if (/\.tsx?$/.test(p)) files.push(p);
  }
}
walk(path.join(root, 'ui/src'));
const index = files.map(p => {
  const text = fs.readFileSync(p, 'utf8');
  const source = ts.createSourceFile(p, text, ts.ScriptTarget.Latest, true, p.endsWith('tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS);
  const rec = {path: path.relative(root,p), lines: text.split('\n').length, sha256: crypto.createHash('sha256').update(text).digest('hex'), imports: [], symbols: [], calls: [], statusLiterals: [], tests: []};
  const line = n => source.getLineAndCharacterOfPosition(n.getStart(source)).line+1;
  function visit(n) {
    if (ts.isImportDeclaration(n)) rec.imports.push({from:n.moduleSpecifier.text, line:line(n), typeOnly:!!n.importClause?.isTypeOnly, clause:n.importClause?.getText(source)});
    if ((ts.isFunctionDeclaration(n) || ts.isClassDeclaration(n) || ts.isInterfaceDeclaration(n) || ts.isTypeAliasDeclaration(n)) && n.name) rec.symbols.push({name:n.name.text,line:line(n),kind:ts.SyntaxKind[n.kind]});
    if (ts.isCallExpression(n)) {
      const callee = n.expression.getText(source);
      rec.calls.push({callee,line:line(n),literals:n.arguments.filter(ts.isStringLiteral).map(a=>a.text)});
      if (/^(it|test)(\.|$)/.test(callee)) rec.tests.push({name:n.arguments[0] && ts.isStringLiteral(n.arguments[0]) ? n.arguments[0].text : '',line:line(n),callee});
    }
    if (ts.isStringLiteral(n) && ['active','stopping','paused','completed','failed','cancelled','building','verifying','recovering','fan_out_running','pending','skipped','graph','legacy'].includes(n.text)) rec.statusLiterals.push({value:n.text,line:line(n)});
    ts.forEachChild(n,visit);
  }
  visit(source);
  return rec;
});
fs.writeFileSync(path.join(out,'ui-structural-index.json'),JSON.stringify(index));
console.log(JSON.stringify({files:index.length,lines:index.reduce((n,r)=>n+r.lines,0),test_files:index.filter(r=>r.tests.length).length,test_declarations:index.reduce((n,r)=>n+r.tests.length,0),status_literal_sites:index.reduce((n,r)=>n+r.statusLiterals.length,0)}));
