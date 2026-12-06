/**
 * Copyright 2025 Beijing Volcano Engine Technology Co., Ltd. All Rights Reserved.
 * SPDX-license-identifier: BSD-3-Clause
 */

export const Disclaimer = 'https://www.volcengine.com/docs/6348/68916';
export const ReversoContext = 'https://www.volcengine.com/docs/6348/68918';
export const UserAgreement = 'https://www.volcengine.com/docs/6348/128955';

/**
 * @note 请求的后端服务地址：
 *       - 优先读取构建时环境变量 REACT_APP_API_BASE
 *       - HTTPS 公网访问（如手机微信点开免登链接走反向代理）默认复用同源 origin
 *       - 本地 HTTP 开发环境沿用同主机 3001 端口，支持局域网访问
 */
const clustered =
  window.location.pathname.startsWith('/talk') ||
  window.location.pathname.startsWith('/service');

export const AIGC_PROXY_HOST =
  process.env.REACT_APP_API_BASE ||
  (clustered
    ? `${window.location.origin}/api/service`
    : window.location.protocol === 'https:'
      ? window.location.origin
      : `http://${window.location.hostname}:3001`);

export interface IScene {
  icon: string;
  name: string;
  questions: string[];
  agentConfig: Record<string, any>;
  llmConfig: Record<string, any>;
  asrConfig: Record<string, any>;
  ttsConfig: Record<string, any>;
}
