import { defineConfig } from '@rspress/core';
import path from 'node:path';

export default defineConfig({
  root: path.join(__dirname, 'docs'),
  title: 'mosswork',
  description: 'AI 在员工电脑上工作，账号、模型与权限留在企业手里。',
  icon: '/mosswork-logo.svg',
  logo: {
    light: '/mosswork-logo.svg',
    dark: '/mosswork-logo.svg',
  },
  lang: 'zh',
  locales: [
    {
      lang: 'zh',
      label: '简体中文',
      title: 'mosswork',
      description: 'AI 在员工电脑上工作，账号、模型与权限留在企业手里。',
    },
    {
      lang: 'en',
      label: 'English',
      title: 'mosswork',
      description: 'AI works on employee devices while accounts, models and permissions stay with IT.',
    },
  ],
  globalStyles: path.join(__dirname, 'theme/index.css'),
  themeConfig: {
    localeRedirect: 'auto',
    socialLinks: [
      {
        icon: 'github',
        mode: 'link',
        content: 'https://github.com/sudoprivacy/mosswork',
      },
    ],
    locales: [
      {
        lang: 'zh',
        label: '简体中文',
        nav: [
          { text: '产品', link: '/product' },
          { text: '部署', link: '/deployment' },
          { text: '文档', link: '/docs/quick-start' },
          { text: '下载', link: '/download' },
        ],
        sidebar: {
          '/product/': [
            {
              text: '产品',
              items: [
                { text: '产品概览', link: '/product' },
                { text: '员工工作台', link: '/product/workspace' },
                { text: '企业协作', link: '/product/collaboration' },
              ],
            },
          ],
          '/deployment/': [
            {
              text: '部署',
              items: [
                { text: '部署概览', link: '/deployment' },
                { text: 'Docker 部署', link: '/deployment/docker' },
              ],
            },
          ],
          '/docs/': [
            {
              text: '使用文档',
              items: [
                { text: '快速开始', link: '/docs/quick-start' },
                { text: '企业客户端指南', link: '/docs/enterprise' },
              ],
            },
          ],
        },
      },
      {
        lang: 'en',
        label: 'English',
        nav: [
          { text: 'Product', link: '/product' },
          { text: 'Deployment', link: '/deployment' },
          { text: 'Docs', link: '/docs/quick-start' },
          { text: 'Download', link: '/download' },
        ],
        sidebar: {
          '/product/': [
            {
              text: 'Product',
              items: [
                { text: 'Overview', link: '/product' },
                { text: 'Employee workspace', link: '/product/workspace' },
                { text: 'Team collaboration', link: '/product/collaboration' },
              ],
            },
          ],
          '/deployment/': [
            {
              text: 'Deployment',
              items: [
                { text: 'Overview', link: '/deployment' },
                { text: 'Docker deployment', link: '/deployment/docker' },
              ],
            },
          ],
          '/docs/': [
            {
              text: 'User docs',
              items: [
                { text: 'Quick start', link: '/docs/quick-start' },
                { text: 'Employee guide', link: '/docs/enterprise' },
              ],
            },
          ],
        },
      },
    ],
    footer: {
      message: 'mosswork · Open-source, self-hosted AI work and collaboration',
    },
  },
});
