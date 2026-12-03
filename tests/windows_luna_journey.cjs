// Hold the same Windows GUI process handle while its human-controlled test model answers.
const { spawn } = require('node:child_process');
const fs = require('node:fs/promises');
const path = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');

module.exports = async function runTrial(artifacts, transportToken) {
  const env = { ...process.env };
  for (const key of Object.keys(env)) {
    if (/^(ACTIONS_|INPUT_|GITHUB_TOKEN$|GH_TOKEN$|NODE_AUTH_TOKEN$)/i.test(key)) delete env[key];
  }
  const { TRIAL_DIR: base, TRIAL_PYTHON: python, SW008_LUNA_EXCHANGE: exchange, FEATURE_EVIDENCE: evidence } = env;
  const work = path.join(base, 'work');
  await fs.mkdir(work);
  const scripts = __dirname;
  function start(name, args, childEnv) {
    const child = spawn(python, ['-I', '-B', '-X', 'utf8', '-X', 'faulthandler', '-u', path.join(scripts, name), ...args],
      { cwd: work, env: childEnv, stdio: 'inherit' });
    const finished = new Promise((resolve, reject) => {
      child.once('error', reject);
      child.once('exit', (code, signal) => {
        console.log(name + ' exited with code ' + code + ', signal ' + signal);
        if (code === 0) resolve();
        else reject(new Error(name + ' exited with code ' + code + ', signal ' + signal));
      });
    });
    // A subprocess may exit while its counterpart is still waiting. Keep that reason available.
    finished.catch(() => {});
    return { child, finished };
  }
  const mission = start('installed_workflow_approval_probe.py', [work, 'luna-live', evidence], env);
  let receiver;
  try {
    const file = path.join(exchange, 'request.json');
    const deadline = Date.now() + 180000;
    for (;;) {
      if (mission.child.exitCode !== null || mission.child.signalCode !== null) {
        await mission.finished;
        throw new Error('Mission finished before issuing its task');
      }
      try { await fs.access(file); break; }
      catch (error) { if (error.code !== 'ENOENT') throw error; }
      if (Date.now() >= deadline) throw new Error('Mission timed out before issuing its task');
      await delay(500);
    }
    const request = JSON.parse(await fs.readFile(file, 'utf8'));
    if (request.schema !== 'sw008-luna-request.v1' || request.github_run_id !== env.GITHUB_RUN_ID) {
      throw new Error('Wrong synthetic task identity');
    }
    await artifacts.uploadArtifact('luna-request-' + env.GITHUB_RUN_ID + '-' + env.GITHUB_RUN_ATTEMPT,
      [file], exchange, { retentionDays: 14 });
    console.log('Published the request for the waiting Mission ' + request.request_id);
    receiver = start('receive_luna_response.py', [], { ...env, GH_TOKEN: transportToken });
    await Promise.all([mission.finished, receiver.finished]);
    const result = JSON.parse(await fs.readFile(path.join(evidence, 'luna-mission.json'), 'utf8'));
    if (result.result !== 'PASS' || result.request_id !== request.request_id) throw new Error('Missing final acceptance for the original task');
  } finally {
    for (const job of [receiver, mission]) {
      if (job && job.child.exitCode === null && job.child.signalCode === null) job.child.kill();
    }
  }
};
