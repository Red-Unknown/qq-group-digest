# 群聊邮局 · 插画制作记录

2026-12-16 通过内置 ImageGen 生成日景原画，再以日景为输入生成同构图的夜景。使用 FFmpeg 的 libwebp 编码器以质量 86 转存，保留原图比例。网页将两幅图嵌入每期 HTML，标题、纸飞机、飘叶与星光由模板独立绘制。

| 文件 | 用途 |
|---|---|
| [campus-day.webp](campus-day.webp) | 日间封面 |
| [campus-night.webp](campus-night.webp) | 夜间封面 |
| [postcat.svg](postcat.svg) | 代码绘制的信封猫图标，用于页头和标签页 |
| [postcat.ico](postcat.ico) | Chromium 渲染矢量图标后以 FFmpeg 封装的 Windows 图标，包含 16、24、32、48、64、128、256 像素七档 |

## 日景生成提示词

```text
Use case: illustration-story
Asset type: Original panoramic landscape key art for the top of a Chinese digital campus newspaper. This is a finished illustration only, no website, print layouts, frames or typography.
Create a stunning 3:1 very wide horizontal panorama, edge-to-edge. A tiny, endearing black-and-white tuxedo postcat with amber eyes, triangular dark ears, white muzzle, white front paws, a little blue postal cap and a vivid vermilion neckerchief fluttering to the RIGHT, seated atop a terracotta roof at the RIGHT third. Cat is holding a folded ivory letter secured with a small vermilion circular seal. A brown leather mailbag with a few envelopes rests beside it. Cat looking attentively up and to the left toward the open sky. Behind it is a scenic Chinese university overlooking a lake, cream lecture halls and a small arched clock tower, copper tiled roofs, a low mountain range fading into the distance and beautiful dramatic ivory sunlit cumulus clouds. Small dots of autumn trees in gold, rust and sage. A few maple leaves framing only the extreme top right. Late-afternoon golden sunlight, honey-colored rim light, clear fresh sky blue and teal shadows, warm atmospheric depth. A polished hand-painted cel-animation background, lyrical travel poster composition and sophisticated gouache texture, thin precise varied ink lines, tactile paint, cinematic color script, crisp charming character. The cat should be instantly legible and a memorable focal point, playful and alert, neither realistic nor 3D. Beautiful artisanal illustration for grown-ups.
Layout critical: Cat's face at x=72%, y=42%, from ears at y=15% to paws at y=83%. Rich detail and color concentrated on right 60 percent of frame. The LEFT 35 percent is luminous pale golden-cream empty sky and soft distant haze blending into the sky at center, intentionally clean for adding a separate title later. Horizon at lower third. Important focal points inside central 70% of image height. Nothing flying in sky; I will animate paper planes and birds separately. No people, no other animals, no words, letters of the alphabet, numbers, logos, written text, signatures or watermarks.
```

## 夜景编辑提示词

```text
Use case: lighting-weather
Asset type: night-time twin for the same digital campus newspaper panorama.
Input: the completed 3:1 campus postcat panorama. Keep its exact width-to-height ratio and frame, composition and SAME positions/scale/silhouettes of all existing elements including the tuxedo postcat, paper envelope, blue cap, red neckerchief, terracotta roofs, satchel, campus, tree branches, lake, hills, clocktower, cloud banks. The only change is time of day. The new artwork will crossfade in-place for the night edition of the same magazine. Make it a gorgeous cinematic deep BLUE NIGHT with indigo and ultramarine blues, luminous turquoise rim lighting and subtle stars, a thin luminous crescent moon in the UPPER CENTER, warm golden lit windows with golden reflections on the water, warm lantern light catching the envelope and softly lighting the cat's vivid amber eyes, scarf and chest. Keep all outside contours and scale the same. Maintain rich natural painted texture, clean charming details and readable cat face. Dark navy-blue low-contrast left third for white text later; no bright moon or lights in the left third. The scene should feel inviting, hushed and quietly magical at night. NO text, numbers, logo, overlay, UI, captions or watermark. No birds or paper planes. Keep edge-to-edge original framing.
```
