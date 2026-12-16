// Validations antispam (MailInBlack, Buzzee, HUMail, SpamRock, SpamNo…) lues à la
// source, dans les boîtes d'envoi, puis déposées sur le tableau de bord.
//
// ManyReach ne transmet pas ces emails (0 sur 9 404 réponses, 16/12/2026) : le
// seul endroit où vit le lien de validation est la boîte qui a reçu l'email.
// Ce script LIT seulement : il ne clique aucun lien et ne modifie aucune boîte.
//
// Usage : node scripts/validations_boites.mjs [--jours 14] [--essai]
//   --essai : affiche le résultat, ne dépose rien.

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const UNDELIV = path.resolve(ROOT, '..', 'Gestion undeliv ovh');
const req = createRequire(path.join(UNDELIV, 'package.json'));
const { ImapFlow } = req('imapflow');
const { simpleParser } = req('mailparser');

const LOG = path.join(ROOT, 'logs', 'validations_boites.log');
const ESSAI = process.argv.includes('--essai');
const iJ = process.argv.indexOf('--jours');
const JOURS = iJ > 0 ? Number(process.argv[iJ + 1]) : 14;
const PARALLELE = 10;

// Mots cherchés côté serveur de messagerie : on ne télécharge que les candidats.
const MOTS = ['mail-buzzee', 'app.mailinblack.com', 'humail', 'security-mail.net', 'spamrock', 'spamno.net', 'oryanoo'];
// Service -> forme exacte du lien de validation (jamais la pub ni le pied de page).
const SERVICES = [
  ['Buzzee', /^https?:\/\/(www\.)?mail-buzzee\.fr\/authentification/i],
  ['MailInBlack', /^https?:\/\/app\.mailinblack\.com\/[^/]+\/invitation/i],
  ['HUMail', /^https?:\/\/(humail\.link|captcha\.security-mail\.net)\/.*captcha\//i],
  ['SpamRock', /^https?:\/\/[a-z0-9-]+\.spamrock\.com\/captcha/i],
  ['SpamNo', /^https?:\/\/spamno\.net\/verify\//i],
  ['Oryanoo', /^https?:\/\/([a-z0-9-]+\.)?oryanoo\.com\/.+/i],
];
const REBOND = /undeliver|non remis|returned to sender|delivery (status|failure)|unzustellbar|onbestel|remise retard/i;

const decoder = (s) => s.replace(/&amp;/g, '&').replace(/&#0?38;/g, '&');

// Passerelles : l'adresse ne dit pas qui est le prospect, son nom affiché si.
const PASSERELLE = /@(.*\.)?(buzzee\.fr|delosmail\.com|mailinblack\.com)$/i;

export function lireValidation({ de, nom, sujet, texte, html }) {
  if (REBOND.test(sujet || '')) return null;
  const liens = [
    ...[...String(html || '').matchAll(/href\s*=\s*["']([^"']+)["']/gi)].map((m) => decoder(m[1])),
    ...(String(texte || '').match(/https?:\/\/[^\s\]<>")]+/g) || []),
  ];
  for (const [filtre, forme] of SERVICES) {
    const lien = liens.find((l) => forme.test(l));
    if (!lien) continue;
    const t = String(texte || '').replace(/\s+/g, ' ');
    const cite = t.match(/(?:destinataire,|email à|message à|L'adresse)\s+([^\s,;<>]+@[^\s,;<>]+?)[,;.]?\s/i)?.[1];
    let contact = (cite || de || '').toLowerCase();
    if (!cite && nom && PASSERELLE.test(contact) && nom.toLowerCase() !== contact) contact = `${nom} (${contact})`;
    let expire = '';
    const jeton = filtre === 'SpamRock' && lien.match(/token=([^&]+)/)?.[1];
    if (jeton) {
      try {
        const exp = JSON.parse(Buffer.from(jeton.split('.')[1], 'base64url').toString()).exp;
        if (exp) expire = new Date(exp * 1000).toISOString();
      } catch { /* jeton illisible : on garde le lien */ }
    }
    return { filtre, lien, contact, expire_le: expire };
  }
  return null;
}

async function comptes() {
  const { mergeAccounts } = await import(pathToFileURL(path.join(UNDELIV, 'lib', 'accounts.mjs')).href);
  const cfg = JSON.parse(fs.readFileSync(path.join(UNDELIV, 'config.json'), 'utf8'));
  return mergeAccounts([].concat(cfg.csv).map((f) => path.join(UNDELIV, f)).filter((f) => fs.existsSync(f))
    .map((f) => ({ text: fs.readFileSync(f, 'utf8'), source: path.basename(f) }))).accounts;
}

const espace = (source) => (String(source).match(/laeris|cmaclim|apina/i)?.[0] || '').toLowerCase();

async function relever(a, depuis) {
  const trouves = [];
  const c = new ImapFlow({ host: a.host || 'ssl0.ovh.net', port: a.port || 993, secure: true,
    auth: { user: a.user, pass: a.password }, logger: false, socketTimeout: 60000 });
  c.on('error', () => { /* coupure : l'appel en cours lève l'erreur */ });
  try {
    await c.connect();
    const verrou = await c.getMailboxLock('INBOX', { readOnly: true });
    try {
      const uids = new Set();
      for (const mot of MOTS) for (const u of (await c.search({ since: depuis, body: mot }, { uid: true })) || []) uids.add(u);
      for (const u of uids) {
        const m = await c.fetchOne(String(u), { source: true }, { uid: true });
        const p = await simpleParser(m.source);
        const v = lireValidation({ de: p.from?.value?.[0]?.address, nom: p.from?.value?.[0]?.name, sujet: p.subject, texte: p.text, html: p.html });
        if (!v || !p.date) continue;
        if (v.expire_le && new Date(v.expire_le) <= new Date()) continue;
        const boite = a.user.toLowerCase();
        trouves.push({ ...v, sujet: p.subject || '', boite, recu_le: p.date.toISOString(), client_id: espace(a.source) });
      }
    } finally { verrou.release(); }
  } finally { try { await c.logout(); } catch { /* déjà fermée */ } }
  return trouves;
}

async function deposer(fiches) {
  const cle = (fs.readFileSync(path.join(ROOT, '.env'), 'utf8').match(/^\s*MANYREACH_API_KEY\s*=\s*(.+?)\s*$/m)?.[1] || '').replace(/^["']|["']$/g, '').trim();
  const maq = JSON.parse(fs.readFileSync(path.resolve(ROOT, '..', 'Outils refonte', 'maquettes-auto.json'), 'utf8')).api;
  const url = new URL('/api/validations', maq).href;
  const corps = JSON.stringify({ fiches });
  const ts = String(Math.floor(Date.now() / 1000));
  const r = await fetch(url, { method: 'POST', body: corps, headers: { 'Content-Type': 'application/json', 'X-Horodatage': ts,
    'X-Signature': crypto.createHmac('sha256', cle).update(`validations|${ts}|${corps}`).digest('hex') } });
  const t = await r.text();
  if (!r.ok) throw new Error(`tableau de bord ${r.status} ${t.slice(0, 120)}`);
  return JSON.parse(t).deposees;
}

async function principal() {
  const depuis = new Date(Date.now() - JOURS * 86400000);
  const liste = await comptes();
  let i = 0, echecs = 0;
  const tous = [];
  await Promise.all(Array.from({ length: PARALLELE }, async () => {
    while (i < liste.length) {
      const a = liste[i++];
      try { tous.push(...await relever(a, depuis)); } catch { echecs++; }
    }
  }));
  // Une ligne par contact et par boîte : la plus récente (son lien est le bon).
  const uniques = new Map();
  for (const f of tous.sort((x, y) => x.recu_le.localeCompare(y.recu_le))) {
    const id = crypto.createHash('sha1').update(`${f.boite}|${f.contact}|${f.lien}`).digest('hex').slice(0, 16);
    uniques.set(`${f.boite}|${f.contact}`, { id, ...f });
  }
  const fiches = [...uniques.values()].sort((x, y) => y.recu_le.localeCompare(x.recu_le)).slice(0, 300);
  const par = {};
  for (const f of fiches) par[f.filtre] = (par[f.filtre] || 0) + 1;
  let suite = 'essai, rien déposé';
  if (!ESSAI) suite = `${await deposer(fiches)} déposées`;
  const ligne = `${new Date().toISOString()} ${liste.length} boîtes (${echecs} en échec), ${fiches.length} validations ${JSON.stringify(par)} : ${suite}`;
  console.log(ligne);
  fs.appendFileSync(LOG, ligne + '\n');
  return fiches;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  principal().then((f) => {
    if (ESSAI) for (const x of f) console.log(`${x.recu_le.slice(0, 16)} ${x.filtre.padEnd(11)} ${x.client_id || 'principal'} ${x.contact.replace(/^(..)[^@]*/, '$1***')} ${new URL(x.lien).host}${x.expire_le ? ' expire ' + x.expire_le.slice(11, 16) : ''}`);
  }).catch((e) => {
    const l = `${new Date().toISOString()} ERREUR ${e.message}`;
    console.error(l); fs.appendFileSync(LOG, l + '\n'); process.exit(1);
  });
}
