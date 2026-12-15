// Traitement d'une opposition / demande RGPD, en une commande, partout.
//
//   node scripts/opposition_rgpd.mjs <email> [--domaine <domaine>] [--dry-run]
//
// 1. ManyReach, TOUS les espaces (principal + workspaces) :
//    - adresse (et domaine si donné) en blacklist → aucun envoi, réimport compris ;
//    - fiche prospect GARDÉE (pour ne jamais la resolliciter) mais vidée de son
//      enrichissement (accroche, custom1-5, secteur, ville, site…), statut Unsub.
// 2. Lead Finder AI :
//    - adresse (et domaine) ajoutés à data/liste-opposition.txt → plus jamais
//      collectée, enrichie ni envoyée, quelle que soit la source ;
//    - lignes la concernant effacées de data/leadfinder.db (contacts, entreprise,
//      signaux, messages, vérifications, suivi ManyReach…) et des exports out/*.json.
// 3. Rapport : logs/rgpd/<email>-<date>.txt (ce qui a été trouvé et effacé,
//    utile pour répondre à la personne et prouver la suppression).
//
// Le domaine n'est PAS déduit d'une adresse grand public (gmail, orange…) :
// on ne blackliste jamais gmail.com. Pour une adresse pro, le domaine de
// l'adresse est ajouté automatiquement.

import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const LF = path.resolve(ROOT, '..', 'Lead Finder AI');
const API = 'https://api.manyreach.com/api/v2/';
const FREEMAIL = /^(gmail|googlemail|hotmail|outlook|live|msn|yahoo|ymail|icloud|me|mac|aol|gmx|laposte|orange|wanadoo|free|sfr|neuf|bbox|numericable|club-internet|aliceadsl|protonmail|proton|tutanota|mail|yandex)\.[a-z.]+$/i;
const CHAMPS_ENRICHIS = ['icebreaker', 'custom1', 'custom2', 'custom3', 'custom4', 'custom5',
  'industry', 'city', 'website', 'company', 'domain', 'country', 'firstName', 'lastName',
  'jobPosition', 'phone', 'linkedin', 'companySize', 'customImageUrl'];

const args = process.argv.slice(2);
const DRY = args.includes('--dry-run');
const email = (args.find((a) => a.includes('@')) || '').trim().toLowerCase();
const iDom = args.indexOf('--domaine');
let domaine = iDom >= 0 ? String(args[iDom + 1] || '').trim().toLowerCase().replace(/^https?:\/\//, '').replace(/^www\./, '').split('/')[0] : '';
if (!email) {
  console.error('Usage : node scripts/opposition_rgpd.mjs <email> [--domaine <domaine>] [--dry-run]');
  process.exit(2);
}
const domEmail = email.split('@')[1];
if (!domaine && domEmail && !FREEMAIL.test(domEmail)) domaine = domEmail;

const rapport = [];
const out = (s) => { console.log(s); rapport.push(s); };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function cleEnv(nom) {
  for (const l of fs.readFileSync(path.join(ROOT, '.env'), 'utf8').split(/\r?\n/)) {
    const m = l.match(new RegExp(`^\\s*${nom}\\s*=\\s*(.+?)\\s*$`));
    if (m) return m[1].replace(/^["']|["']$/g, '').trim();
  }
  return null;
}

async function call(key, method, url, body) {
  for (let i = 0; i < 10; i++) {
    const r = await fetch(API + url, { method, headers: { 'X-API-Key': key, 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined });
    if (r.status === 429) { await sleep(10000); continue; }
    const t = await r.text();
    await sleep(1100);
    let j = null; try { j = JSON.parse(t); } catch { /* texte brut */ }
    return { status: r.status, json: j, text: t };
  }
  return { status: 429, json: null, text: 'trop de requêtes' };
}

async function manyreach() {
  out(`\n== ManyReach (${DRY ? 'simulation' : 'réel'}) ==`);
  const main = cleEnv('MANYREACH_API_KEY');
  if (!main) throw new Error('MANYREACH_API_KEY absente du .env');
  const ws = (await call(main, 'GET', 'workspaces')).json?.items || [];
  const espaces = [['Principal', main], ...ws.map((w) => [w.title, w.apiKey])];
  for (const [nom, k] of espaces) {
    const bits = [];
    if (!DRY) {
      const b = await call(k, 'POST', 'blacklist/emails', { emails: [email] });
      bits.push(`adresse blacklistée (${b.status})`);
      if (domaine) {
        const d = await call(k, 'POST', 'blacklist/domains', { domains: [domaine] });
        bits.push(`domaine ${domaine} blacklisté (${d.status})`);
      }
      const c = await call(k, 'GET', 'blacklist/emails/check?email=' + encodeURIComponent(email));
      bits.push(`vérif : ${c.json?.blacklisted ? 'bloquée' : 'NON BLOQUÉE ⚠'}`);
    }
    const ps = ((await call(k, 'GET', 'prospects?email=' + encodeURIComponent(email))).json?.items || [])
      .filter((p) => String(p.email).toLowerCase() === email);
    for (const p of ps) {
      const full = (await call(k, 'GET', `prospects/${p.prospectId}`)).json || p;
      const x = full.item || full;
      const presents = CHAMPS_ENRICHIS.filter((f) => x[f] !== undefined && x[f] !== null && x[f] !== '');
      out(`  ${nom} : fiche ${p.prospectId} (créée le ${String(x.createdAt).slice(0, 10)}, liste ${x.baseListId}) — données : ${presents.join(', ') || 'aucune'}`);
      if (!DRY) {
        const vide = Object.fromEntries(presents.map((f) => [f, '']));
        vide.sendingStatus = 'Unsub';
        const r = await call(k, 'PATCH', `prospects/${p.prospectId}`, vide);
        bits.push(`fiche ${p.prospectId} vidée + Unsub (${r.status})`);
      }
    }
    if (!ps.length) bits.push('aucune fiche');
    out(`  ${nom.padEnd(16)} ${bits.join(' | ')}`);
  }
}

function leadFinder() {
  out(`\n== Lead Finder AI (${DRY ? 'simulation' : 'réel'}) ==`);
  // 1) Liste d'opposition
  const liste = path.join(LF, 'data', 'liste-opposition.txt');
  const deja = fs.existsSync(liste) ? fs.readFileSync(liste, 'utf8').toLowerCase().split(/\r?\n/).map((l) => l.trim()) : [];
  const ajouts = [email, domaine].filter((v) => v && !deja.includes(v));
  if (ajouts.length && !DRY) fs.appendFileSync(liste, (deja.length && !deja.at(-1) ? '' : '\n') + ajouts.join('\n') + '\n');
  out(`  liste d'opposition : ${ajouts.length ? 'ajout de ' + ajouts.join(', ') : 'déjà présente'}`);

  // 2) Base SQLite : effacement générique de tout ce qui la concerne
  const db_path = path.join(LF, 'data', 'leadfinder.db');
  if (fs.existsSync(db_path)) {
    const req = createRequire(path.join(LF, 'package.json'));
    const Database = req('better-sqlite3');
    const db = new Database(db_path, { readonly: DRY, timeout: 15000 });
    const tables = db.prepare("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").all().map((r) => r.name);
    const cols = Object.fromEntries(tables.map((t) => [t, db.prepare(`PRAGMA table_info("${t}")`).all().map((c) => c.name)]));
    const has = (t, c) => cols[t].includes(c);
    const dom = domaine || null;
    // Entreprises visées : celles des contacts à cette adresse + celles du domaine.
    const compIds = new Set();
    if (has('contacts', 'email')) db.prepare('SELECT company_id FROM contacts WHERE LOWER(email) = ?').all(email).forEach((r) => r.company_id && compIds.add(r.company_id));
    if (dom && tables.includes('companies')) db.prepare('SELECT id FROM companies WHERE LOWER(domain) = ?').all(dom).forEach((r) => compIds.add(r.id));
    const ids = [...compIds];
    const contactIds = tables.includes('contacts')
      ? db.prepare(`SELECT id FROM contacts WHERE LOWER(email) = ? ${ids.length ? `OR company_id IN (${ids.map(() => '?').join(',')})` : ''}`).all(email, ...ids).map((r) => r.id)
      : [];
    const plan = [];
    for (const t of tables) {
      const conds = []; const params = [];
      for (const c of cols[t]) {
        if (/^(email|e_mail|mail|adresse|prospect_email)$/i.test(c)) { conds.push(`LOWER("${c}") = ?`); params.push(email); }
        if (dom && /^(domain|domaine|domaine_utile)$/i.test(c)) { conds.push(`LOWER("${c}") = ?`); params.push(dom); }
      }
      if (ids.length && has(t, 'company_id')) { conds.push(`company_id IN (${ids.map(() => '?').join(',')})`); params.push(...ids); }
      if (contactIds.length && has(t, 'contact_id')) { conds.push(`contact_id IN (${contactIds.map(() => '?').join(',')})`); params.push(...contactIds); }
      if (t === 'companies' && ids.length) { conds.push(`id IN (${ids.map(() => '?').join(',')})`); params.push(...ids); }
      if (t === 'contacts' && contactIds.length) { conds.push(`id IN (${contactIds.map(() => '?').join(',')})`); params.push(...contactIds); }
      if (!conds.length) continue;
      const where = conds.join(' OR ');
      const n = db.prepare(`SELECT COUNT(*) n FROM "${t}" WHERE ${where}`).get(...params).n;
      if (n) plan.push({ t, where, params, n });
    }
    if (!DRY && plan.length) {
      db.pragma('foreign_keys = OFF');
      db.transaction(() => { for (const p of plan) db.prepare(`DELETE FROM "${p.t}" WHERE ${p.where}`).run(...p.params); })();
    }
    out(`  base : ${plan.length ? plan.map((p) => `${p.t} ${p.n}`).join(', ') : 'rien trouvé'}${DRY ? ' (non effacé)' : ' → effacé'}`);
    db.close();
  }

  // 3) Exports JSON (out/*.json) : on retire les lignes qui la concernent
  const outDir = path.join(LF, 'out');
  let fichiers = 0, lignes = 0;
  if (fs.existsSync(outDir)) {
    const vise = (o) => {
      const s = JSON.stringify(o).toLowerCase();
      return s.includes(email) || (dom2() && (String(o?.domain || '').toLowerCase() === domaine || String(o?.website || '').toLowerCase().includes(domaine)));
    };
    const dom2 = () => !!domaine;
    const nettoie = (v) => {
      if (Array.isArray(v)) { const avant = v.length; const r = v.filter((o) => !vise(o)).map(nettoie); lignes += avant - r.length; return r; }
      if (v && typeof v === 'object') return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, nettoie(x)]));
      return v;
    };
    for (const f of fs.readdirSync(outDir).filter((n) => /\.(json|csv|txt|jsonl)$/i.test(n))) {
      const p = path.join(outDir, f);
      const txt = fs.readFileSync(p, 'utf8');
      const low = txt.toLowerCase();
      if (!low.includes(email) && !(domaine && low.includes(domaine))) continue;
      fichiers++;
      if (DRY) continue;
      if (/\.(csv|txt|jsonl)$/i.test(f)) {
        const keep = txt.split(/\r?\n/).filter((l) => { const x = l.toLowerCase(); const hit = x.includes(email) || (domaine && x.includes(domaine)); if (hit) lignes++; return !hit; });
        fs.writeFileSync(p, keep.join('\n'));
      } else {
        try { fs.writeFileSync(p, JSON.stringify(nettoie(JSON.parse(txt)), null, 2)); } catch (e) { out(`  ⚠ ${f} illisible (${e.message}) : à nettoyer à la main`); }
      }
    }
  }
  out(`  exports out/ : ${fichiers} fichier(s)${DRY ? '' : `, ${lignes} ligne(s) retirée(s)`}`);
}

(async () => {
  out(`Opposition RGPD — ${email}${domaine ? ` + domaine ${domaine}` : ''} — ${new Date().toISOString()}`);
  await manyreach();
  leadFinder();
  if (!DRY) {
    const dir = path.join(ROOT, 'logs', 'rgpd');
    fs.mkdirSync(dir, { recursive: true });
    const f = path.join(dir, `${email.replace(/[^a-z0-9@._-]/g, '_')}-${new Date().toISOString().slice(0, 10)}.txt`);
    fs.appendFileSync(f, rapport.join('\n') + '\n\n'); // ajout : un 2e passage ne doit pas effacer la trace du 1er
    console.log(`\nRapport : ${f}`);
  }
})().catch((e) => { console.error('ERREUR', e.message); process.exit(1); });
