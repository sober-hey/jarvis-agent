/**
 * 仅给对拍用的解析钩子：上游 TS 内部一律写 `import ... from './x.js'`（TS 的
 * ESM 惯例，编译后才存在 .js），而 node 直接跑 .ts 源码时没有编译这一步。
 *
 * 这个钩子只做一件事：**在 vendor 目录里**把 `.js` 说明符改指向同名 `.ts`。
 * 它不改任何代码内容，只改解析，所以"跑的是上游原文"这件事仍然成立。
 */

export async function resolve(specifier, context, next) {
  if (
    specifier.endsWith('.js') &&
    context.parentURL &&
    context.parentURL.includes('/vendor/digital-life-core/')
  ) {
    try {
      return await next(specifier, context)
    } catch (error) {
      if (error?.code !== 'ERR_MODULE_NOT_FOUND') throw error
      return next(`${specifier.slice(0, -3)}.ts`, context)
    }
  }
  return next(specifier, context)
}
