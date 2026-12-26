// Parse JS/TS without executing the files. Compare call sites with the previous
// version of the same file so an unrelated edit need not rewrite a legacy suite.
import { spawnSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import ts from 'typescript'

const factories = new Set([
  'fn', 'spyOn', 'mock', 'doMock', 'mockObject', 'createMockFromModule',
  'unstable_mockModule', 'stubGlobal', 'stubEnv', 'method', 'getter', 'setter', 'module',
])
const frameworks = new Set(['vitest', '@jest/globals', 'node:test', 'node:test/reporters'])
const dedicated = new Set(['sinon', '@sinonjs/fake-timers', 'jest-mock', '@vitest/spy', 'testdouble'])

function findings(path, text) {
  const source = ts.createSourceFile(path, text, ts.ScriptTarget.Latest, true)
  const names = new Set(['vi', 'vitest', 'jest'])
  const matches = []
  function record(node) {
    const { line } = source.getLineAndCharacterOfPosition(node.getStart(source))
    matches.push({ line: line + 1, code: node.getText(source) })
  }
  function visit(node) {
    if (ts.isImportDeclaration(node) && ts.isStringLiteral(node.moduleSpecifier)) {
      const pkg = node.moduleSpecifier.text
      if (dedicated.has(pkg)) record(node.moduleSpecifier)
      const bindings = node.importClause?.namedBindings
      if (frameworks.has(pkg) && bindings && ts.isNamedImports(bindings)) {
        for (const item of bindings.elements) {
          const name = (item.propertyName ?? item.name).text
          if (['vi', 'vitest', 'jest', 'mock'].includes(name)) names.add(item.name.text)
        }
      }
    }
    if (ts.isCallExpression(node) && node.arguments.length &&
        (node.expression.kind === ts.SyntaxKind.ImportKeyword ||
         (ts.isIdentifier(node.expression) && node.expression.text === 'require'))) {
      const pkg = node.arguments[0]
      if (ts.isStringLiteral(pkg) && dedicated.has(pkg.text)) record(pkg)
    }
    if (ts.isPropertyAccessExpression(node) || ts.isElementAccessExpression(node)) {
      const member = ts.isPropertyAccessExpression(node) ? node.name : node.argumentExpression
      const owner = node.expression
      const receiver = ts.isIdentifier(owner) ? owner.text :
        ts.isPropertyAccessExpression(owner) ? owner.name.text : ''
      if (factories.has(member.text) && (names.has(receiver) || receiver === 'mock')) {
        record(ts.isCallExpression(node.parent) && node.parent.expression === node ? node.parent : node)
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  return matches
}

for (const path of process.argv.slice(2)) {
  const current = findings(path, readFileSync(path, 'utf8'))
  if (!current.length) continue
  const previous = spawnSync('git', ['show', 'HEAD:./' + path], { encoding: 'utf8' })
  const remaining = new Map()
  if (previous.status === 0) {
    for (const { code } of findings(path, previous.stdout)) {
      remaining.set(code, (remaining.get(code) ?? 0) + 1)
    }
  }
  for (const { line, code } of current) {
    if (remaining.get(code)) {
      remaining.set(code, remaining.get(code) - 1)
      continue
    }
    console.error(path + ':' + line + ': new mocking tool ' + code.split('\n')[0].slice(0, 80) +
      '. Inject a real dependency or an explicit test implementation.')
    process.exitCode = 1
  }
}
