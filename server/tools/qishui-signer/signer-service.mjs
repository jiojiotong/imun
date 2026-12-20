#!/usr/bin/env node
// Qishui app-signature service: official bdms.node under Wine/Windows.
// POST /sign {url, method, body, headers, ts_ms} -> {ok, headers:{X-Helios,X-Medusa}}
// Binds 127.0.0.1 only; optional QISHUI_SIGNER_TOKEN bearer check.
import http from 'node:http'
import crypto from 'node:crypto'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const bdmsPath = process.env.QISHUI_BDMS_PATH || ''
if (!bdmsPath) { console.error('QISHUI_BDMS_PATH required'); process.exit(1) }
const bdms = require(bdmsPath)
let initialisedDeviceId = ''

function sign(request) {
    let deviceId = ''
    try {
        const url = new URL(String(request.url || ''))
        deviceId = url.searchParams.get('device_id') || url.searchParams.get('fp') || ''
    } catch { /* ignore */ }
    if (!deviceId) throw new Error('missing device_id')
    if (initialisedDeviceId !== deviceId) {
        bdms.init({ deviceId })
        initialisedDeviceId = deviceId
    }
    const headerLines = Object.entries(request.headers || {})
        .filter(([n, v]) => n && (typeof v === 'string' || typeof v === 'number'))
        .flatMap(([n, v]) => [`${n}\r\n${v}`]).join('\r\n')
    const raw = bdms.generateHttpSignatureHeaders(String(request.url || ''), headerLines) || ''
    const fields = raw.split('\r\n').filter(s => s.trim())
    const headers = {}
    for (let i = 0; i + 1 < fields.length; i += 2) headers[fields[i]] = fields[i + 1]
    if (!headers['X-Helios'] || !headers['X-Medusa']) throw new Error('incomplete signature')
    return { ok: true, headers }
}

const token = process.env.QISHUI_SIGNER_TOKEN || ''
const port = Number(process.env.QISHUI_SIGNER_PORT || 18125)
if (!Number.isInteger(port) || port < 1 || port > 65535) {
    console.error('QISHUI_SIGNER_PORT invalid'); process.exit(1)
}
http.createServer((req, res) => {
    const send = (code, obj) => {
        res.writeHead(code, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify(obj))
    }
    if (req.method === 'GET' && req.url === '/healthz') return send(200, { ok: true })
    if (req.method !== 'POST' || req.url !== '/sign') return send(404, { ok: false })
    if (token) {
        const given = Buffer.from(String(req.headers.authorization || ''))
        const wanted = Buffer.from(`Bearer ${token}`)
        if (given.length !== wanted.length ||
            !crypto.timingSafeEqual(given, wanted)) {
            return send(401, { ok: false })
        }
    }
    const chunks = []
    let size = 0
    req.on('data', c => {
        size += c.length
        if (size > 262144) { send(413, { ok: false }); req.destroy() }
        else chunks.push(c)
    })
    req.on('end', () => {
        try {
            const payload = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')
            if (!payload.url) return send(400, { ok: false, error: 'url required' })
            send(200, sign(payload))
        } catch (e) {
            // Do not echo bdms internals to callers; the detail
            // belongs in this service's own log.
            console.error('sign failed:', e && e.message ? e.message : e)
            send(500, { ok: false, error: 'sign failed' })
        }
    })
}).listen(port, '127.0.0.1', () => console.log(`qishui signer on 127.0.0.1:${port}`))
