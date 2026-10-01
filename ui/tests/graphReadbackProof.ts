import { spawn } from 'node:child_process';
import { resolve } from 'node:path';
import type { NodeDetailResponse, RunResponse, RunTraceResponse } from '../src/types';

export interface GraphReadbackProof {
  completed: boolean;
  model_transport_used: boolean;
  responses: {
    '/detail': RunResponse;
    '/trace': RunTraceResponse;
    '/trace?limit=1': RunTraceResponse;
    '/trace-second-page': RunTraceResponse;
    '/node': NodeDetailResponse;
  };
}

/** Real scripted graph execution and ASGI reads; no model or HTTP stubs. */
export async function readGraphProof(environment: NodeJS.ProcessEnv = process.env): Promise<GraphReadbackProof> {
  const repo = resolve(process.cwd(), '..');
  // Git hooks export checkout/index settings; the probe owns disposable repositories.
  const childEnvironment = Object.fromEntries(Object.entries(environment).filter(([key]) => !key.startsWith('GIT_')));
  return new Promise<GraphReadbackProof>((resolveProof, reject) => {
    const child = spawn('uv', ['run', '--no-sync', '--offline', 'python', 'tests/integration/graph_readback_probe.py'], {
      cwd: repo,
      env: { ...childEnvironment, PYTHONPATH: `${repo}/src:${repo}`, UV_CACHE_DIR: environment.UV_CACHE_DIR ?? '/tmp/task-world-ui-contract-uv-cache' },
    });
    let stdout = '';
    let stderr = '';
    child.stdout.setEncoding('utf8').on('data', chunk => { stdout += chunk; });
    child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk; });
    child.on('error', reject);
    child.on('close', code => {
      if (code !== 0) return reject(new Error(`Graph readback proof failed: ${stderr}`));
      const line = stdout.split('\n').find(value => value.startsWith('GRAPH_READBACK_RESULT='));
      if (!line) return reject(new Error(`No graph proof: ${stdout} ${stderr}`));
      resolveProof(JSON.parse(line.slice('GRAPH_READBACK_RESULT='.length)) as GraphReadbackProof);
    });
  });
}
