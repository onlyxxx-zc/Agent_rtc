/**
 * Copyright 2025 Beijing Volcano Engine Technology Co., Ltd. All Rights Reserved.
 * SPDX-license-identifier: BSD-3-Clause
 */

import { BrowserRouter, Routes, Route } from 'react-router-dom';
import MainPage from './pages/MainPage';
import AgentWorkbench from './pages/AgentWorkbench';
import '@arco-design/web-react/dist/css/arco.css';

function App() {
  console.warn('运行问题可参考 README 内容进行排查');
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/talk" element={<MainPage />} />
        <Route path="/talk/c/:conversationId" element={<MainPage />} />
        <Route path="/service" element={<AgentWorkbench />} />
        <Route path="/service/c/:conversationId" element={<AgentWorkbench />} />
        <Route path="/agent" element={<AgentWorkbench />} />
        <Route path="/agent/c/:conversationId" element={<AgentWorkbench />} />
        <Route path="/">
          <Route index element={<MainPage />} />
          <Route path="c/:conversationId" element={<MainPage />} />
          <Route path="*" element={<MainPage />} />
        </Route>
      </Routes>
    </BrowserRouter>
  );
}

export default App;
