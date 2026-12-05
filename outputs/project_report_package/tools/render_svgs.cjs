const fs = require("fs");
const path = require("path");
const sharp = require("C:/Program Files/WindowsApps/OpenAI.CodexPrimaryRuntime.v26-1204-27-0_26.1204.27.0_x64__3k8sg7r9htsxt/dependencies/node/node_modules/sharp/dist/index.cjs");
const root = process.argv[2];
function walk(dir) {
  return fs.readdirSync(dir, {withFileTypes:true}).flatMap(e => e.isDirectory()
    ? walk(path.join(dir,e.name)) : [path.join(dir,e.name)]);
}
(async () => {
  for (const src of walk(root).filter(p => p.toLowerCase().endsWith('.svg'))) {
    const dest = src.slice(0,-4) + '.png';
    await sharp(src, {density:180}).resize({width:2000, withoutEnlargement:true}).png().toFile(dest);
  }
})().catch(e => {console.error(e); process.exit(1);});
