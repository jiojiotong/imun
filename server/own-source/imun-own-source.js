/*!
 * @name imun自有源
 * @description 汽水音乐直连，接口在自己的服务器上（imun），只给自己用
 * @version 1.0.0
 * @author imun
 * @homepage https://api.anyther.top/imun/admin/
 */
// Template: __IMUN_OWN_SOURCE_TOKEN__ is replaced with the real token
// when the script is stored in production; never commit a real token.
const { EVENT_NAMES, request, on, send } = globalThis.lx

const API = 'https://api.anyther.top/imun/source/qs/music-url'
const TOKEN = '__IMUN_OWN_SOURCE_TOKEN__'

on(EVENT_NAMES.request, ({ source, action, info }) => {
  if (source !== 'qs' || action !== 'musicUrl') {
    return Promise.reject(new Error('unsupported'))
  }
  const musicInfo = (info && info.musicInfo) || {}
  const trackId = String(musicInfo.songmid || musicInfo.id || '')
  const quality = (info && info.type) || '320k'
  if (!trackId) return Promise.reject(new Error('no track id'))
  return new Promise((resolve, reject) => {
    request(API, {
      method: 'POST',
      timeout: 12000,
      headers: {
        'Content-Type': 'application/json',
        Authorization: 'Bearer ' + TOKEN,
      },
      body: JSON.stringify({ track_id: trackId, quality }),
    }, (err, resp) => {
      if (err) return reject(err)
      let data = resp && resp.body
      if (typeof data === 'string') {
        try { data = JSON.parse(data) } catch (e) { data = null }
      }
      if (!resp || resp.statusCode !== 200 || !data || !data.url) {
        return reject(new Error((data && data.error) || ('http ' + (resp && resp.statusCode))))
      }
      resolve(data.url)
    })
  })
})

send(EVENT_NAMES.inited, {
  status: true,
  openDevTools: false,
  sources: {
    qs: {
      name: '汽水音乐',
      type: 'music',
      actions: ['musicUrl'],
      qualitys: ['128k', '320k'],
    },
  },
})
