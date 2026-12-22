import { defineConfig } from '@rspress/core';
import path from 'node:path';

const productLinks = {
  zh: [
    { text: '产品概览', link: '/product' },
    { text: '员工工作台', link: '/product/workspace' },
    { text: '企业知识库', link: '/docs/guides/knowledge' },
    { text: '企业协作', link: '/product/collaboration' },
    { text: '企业管理', link: '/docs/guides/administration' },
  ],
  en: [
    { text: 'Product overview', link: '/product' },
    { text: 'Employee workspace', link: '/product/workspace' },
    { text: 'Company knowledge', link: '/docs/guides/knowledge' },
    { text: 'Team collaboration', link: '/product/collaboration' },
    { text: 'Administration', link: '/docs/guides/administration' },
  ],
};

export default defineConfig({
  root: path.join(__dirname, 'docs'),
  title: 'mosswork',
  description: 'AI 在员工电脑上工作，账号、模型与权限留在企业手里。',
  icon: '/mosswork-logo.svg',
  head: [
    (route) => {
      const isEnglish = route.lang === 'en';
      const isHome = route.pureRoutePath === '/';
      const title = isEnglish
        ? 'mosswork · AI work on employee devices'
        : 'mosswork · AI 在员工电脑上工作';
      const description = isEnglish
        ? 'An open-source, self-hosted AI work and collaboration platform for companies.'
        : '开源、自托管的企业 AI 工作与协作平台。';
      const image = isEnglish ? '/og-en.png' : '/og-zh.png';
      const tags = [
        `<meta property="og:type" content="website">`,
        `<meta property="og:image" content="${image}">`,
        `<meta name="twitter:card" content="summary_large_image">`,
        `<meta name="twitter:image" content="${image}">`,
      ];
      if (isHome) {
        tags.push(
          `<meta property="og:title" content="${title}">`,
          `<meta property="og:description" content="${description}">`,
          `<meta name="twitter:title" content="${title}">`,
          `<meta name="twitter:description" content="${description}">`,
        );
      }
      return tags.join('');
    },
  ],
  logo: '/mosswork-mark.svg',
  logoText: 'mosswork',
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
          { text: '产品', items: productLinks.zh },
          { text: '部署', link: '/deployment' },
          { text: '文档', link: '/docs/enterprise' },
          { text: '下载', link: '/download' },
        ],
        sidebar: {
          '/product': [
            {
              text: '产品',
              items: productLinks.zh,
            },
          ],
          '/deployment': [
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
              text: '开始使用',
              items: [
                { text: '使用指南', link: '/docs/enterprise' },
                { text: '快速开始', link: '/docs/quick-start' },
                { text: '核心概念', link: '/docs/concepts' },
              ],
            },
            {
              text: '员工工作台',
              items: [
                { text: '桌面任务与文件', link: '/docs/guides/local-tasks' },
                { text: '专家、技能与资源市场', link: '/docs/guides/experts' },
                { text: '知识库与引用', link: '/docs/guides/knowledge' },
                { text: '通讯录、群聊与转发', link: '/docs/guides/collaboration' },
              ],
            },
            {
              text: '服务端功能与管理',
              items: [
                { text: '自动化、通道与连接器', link: '/docs/guides/automation' },
                { text: '工作台、远程桌面与 ACP', link: '/docs/guides/server-tools' },
                { text: '模型、员工与资源授权', link: '/docs/guides/administration' },
                { text: '配置、更新与故障诊断', link: '/docs/guides/maintenance' },
              ],
            },
          ],
        },
      },
      {
        lang: 'en',
        label: 'English',
        nav: [
          { text: 'Product', items: productLinks.en },
          { text: 'Deployment', link: '/deployment' },
          { text: 'Docs', link: '/docs/enterprise' },
          { text: 'Download', link: '/download' },
        ],
        sidebar: {
          '/en/product': [
            {
              text: 'Product',
              items: productLinks.en,
            },
          ],
          '/en/deployment': [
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
              text: 'Get started',
              items: [
                { text: 'User guide', link: '/docs/enterprise' },
                { text: 'Quick start', link: '/docs/quick-start' },
                { text: 'Core concepts', link: '/docs/concepts' },
              ],
            },
            {
              text: 'Employee workspace',
              items: [
                { text: 'Desktop tasks and files', link: '/docs/guides/local-tasks' },
                { text: 'Experts, skills and Marketplace', link: '/docs/guides/experts' },
                { text: 'Knowledge bases and citations', link: '/docs/guides/knowledge' },
                { text: 'Contacts, groups and forwarding', link: '/docs/guides/collaboration' },
              ],
            },
            {
              text: 'Server features and administration',
              items: [
                { text: 'Automation, channels and connectors', link: '/docs/guides/automation' },
                { text: 'Workbench, remote desktop and ACP', link: '/docs/guides/server-tools' },
                { text: 'Models, employees and access', link: '/docs/guides/administration' },
                { text: 'Configuration, updates and diagnostics', link: '/docs/guides/maintenance' },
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
