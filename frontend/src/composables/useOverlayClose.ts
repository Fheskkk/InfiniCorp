/**
 * 弹窗遮罩点击关闭。
 *
 * 只有「按下」和「松开」都落在遮罩本身时才关闭。在弹窗里按下鼠标（拖选输入框文字、
 * 拖动滚动条）再拖到遮罩上松开时，浏览器会把 click 派发给两者的共同祖先（遮罩）；
 * 只写 `@click.self` 会把弹窗误关，已填内容全部丢失。
 * 判断方式与 Bootstrap、Element Plus、Ant Design 的遮罩关闭一致。
 *
 * 只认鼠标左键：右键、中键不会产生 click，记录下来的状态会一直残留，
 * 之后用键盘在弹窗里触发的 click 会被误当成点遮罩。
 *
 * 用法：在 <script setup> 里为每个弹窗创建一次，模板里整体绑定。
 *   const wizardOverlay = overlayClose(() => { wizard.value = false })
 *   <div class="modal-overlay" v-bind="wizardOverlay">…</div>
 * 不要在模板里直接调用 overlayClose(...)：每次渲染都会得到新的记录状态，
 * 按下与松开之间发生重绘时会丢失判断依据。
 */
export function overlayClose(onClose: () => void) {
  let downOnOverlay = false
  let upOnOverlay = false
  return {
    onMousedown(event: MouseEvent) {
      downOnOverlay = event.button === 0 && event.target === event.currentTarget
      upOnOverlay = false
    },
    onMouseup(event: MouseEvent) {
      upOnOverlay = event.button === 0 && event.target === event.currentTarget
    },
    onClick(event: MouseEvent) {
      const shouldClose = downOnOverlay && upOnOverlay && event.target === event.currentTarget
      downOnOverlay = false
      upOnOverlay = false
      if (shouldClose) onClose()
    },
  }
}
