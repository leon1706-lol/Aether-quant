import { useEffect, useMemo } from 'react'
import { CanvasTexture, LinearFilter, SRGBColorSpace } from 'three'

interface LabelImage {
  texture: CanvasTexture
  aspect: number
}

function drawLabel(text: string, color: string, background: string): LabelImage | null {
  const canvas = document.createElement('canvas')
  const context = canvas.getContext('2d')
  if (!context) return null
  const fontSize = 44
  const paddingX = 22
  const height = 76
  context.font = `600 ${fontSize}px system-ui, sans-serif`
  const width = Math.ceil(context.measureText(text).width) + paddingX * 2
  canvas.width = width
  canvas.height = height
  // resizing the canvas resets its state
  context.font = `600 ${fontSize}px system-ui, sans-serif`
  context.textAlign = 'center'
  context.textBaseline = 'middle'
  context.fillStyle = background
  context.beginPath()
  context.roundRect(0, 0, width, height, 14)
  context.fill()
  context.fillStyle = color
  context.fillText(text, width / 2, height / 2 + 2)
  const texture = new CanvasTexture(canvas)
  texture.colorSpace = SRGBColorSpace
  texture.minFilter = LinearFilter
  texture.generateMipmaps = false
  return { texture, aspect: width / height }
}

/**
 * A text label inside a three.js scene, drawn as a sprite from a canvas texture.
 *
 * drei's <Html> mounts a second React root inside the canvas wrapper and unmounts it during the parent's commit, which React 19
 * answers with an uncaught "removeChild" NotFoundError every time a scene is left. A sprite has no DOM, so nothing to detach.
 */
export function SceneLabel({
  text,
  position = [0, 0, 0],
  height = 0.7,
  color = '#ffffff',
  background = 'rgba(0, 0, 0, 0.62)',
}: {
  text: string
  position?: [number, number, number]
  height?: number
  color?: string
  background?: string
}) {
  const image = useMemo(() => drawLabel(text, color, background), [text, color, background])
  useEffect(() => () => image?.texture.dispose(), [image])
  if (!image) return null
  return (
    <sprite position={position} scale={[height * image.aspect, height, 1]} renderOrder={10}>
      <spriteMaterial map={image.texture} transparent depthTest={false} depthWrite={false} toneMapped={false} />
    </sprite>
  )
}
