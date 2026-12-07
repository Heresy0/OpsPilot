import { mkdir, readFile, writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import vue from '@vitejs/plugin-vue'
import { build } from 'vite'

const root = fileURLToPath(new URL('..', import.meta.url))
const destination = resolve(root, '../../output/incident-demo.html')
const bundle = await build({
  root,
  configFile: false,
  plugins: [vue()],
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  build: {
    write: false,
    lib: { entry: resolve(root, 'src/demo.ts'), name: 'IncidentDemo', formats: ['iife'] },
  },
})
const outputs = (Array.isArray(bundle) ? bundle : [bundle]).flatMap(result => result.output)
const script = outputs.find(output => output.type === 'chunk' && output.isEntry)
const styles = outputs.find(output => output.type === 'asset' && output.fileName.endsWith('.css'))
if (!script || !styles || outputs.length !== 2) throw new Error('演示构建应只生成一个脚本和一个样式文件。')
const favicon = (await readFile(resolve(root, 'src/assets/opspilot.png'))).toString('base64')

const html = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; font-src data:; img-src data:; form-action 'none'; base-uri 'none'">
  <title>OpsPilot · 本地演示</title>
  <link rel="icon" type="image/png" href="data:image/png;base64,${favicon}">
  <style>${String(styles.source).replace(/<\/style/gi, '<\\/style')}</style>
</head>
<body>
  <div id="app"></div>
  <script>${script.code.replace(/<\/script/gi, '<\\/script')}</script>
</body>
</html>
`

await mkdir(dirname(destination), { recursive: true })
await writeFile(destination, html)
console.log(`演示页面：${destination}`)
