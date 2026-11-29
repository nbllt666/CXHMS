import { apiClient } from './client';

// ========== Graph Database APIs ==========
// 从 client.ts 拆分：图节点/边/遍历/算法/导出。

export const graphApi = {
  async createNode(data: { type: string; properties?: Record<string, unknown>; text_content?: string }, agentId: string = 'default') {
    // A6: 图库依赖按 query 参数解析 agent，body 里的 agent_id 只用于行归属
    const response = await apiClient.post('/api/graph/nodes', { ...data, agent_id: agentId }, { params: { agent_id: agentId } });
    return response.data;
  },

  async getNodes(params?: { node_type?: string; limit?: number; offset?: number; agent_id?: string }) {
    const response = await apiClient.get('/api/graph/nodes/search', { params });
    return response.data;
  },

  async getNode(nodeId: string, agentId: string = 'default') {
    const response = await apiClient.get(`/api/graph/nodes/${nodeId}`, { params: { agent_id: agentId } });
    return response.data;
  },

  async updateNode(nodeId: string, data: { type?: string; properties?: Record<string, unknown>; text_content?: string }, agentId: string = 'default') {
    const response = await apiClient.put(`/api/graph/nodes/${nodeId}`, { ...data, agent_id: agentId }, { params: { agent_id: agentId } });
    return response.data;
  },

  async deleteNode(nodeId: string, cascade: boolean = true, agentId: string = 'default') {
    const response = await apiClient.delete(`/api/graph/nodes/${nodeId}`, { params: { cascade, agent_id: agentId } });
    return response.data;
  },

  async createEdge(data: { source_id: string; target_id: string; relation_type: string; properties?: Record<string, unknown>; text_content?: string }, agentId: string = 'default') {
    const response = await apiClient.post('/api/graph/edges', { ...data, agent_id: agentId }, { params: { agent_id: agentId } });
    return response.data;
  },

  async getEdges(params?: { relation_type?: string; source_id?: string; target_id?: string; limit?: number; offset?: number; agent_id?: string }) {
    const response = await apiClient.get('/api/graph/edges/search', { params });
    return response.data;
  },

  async deleteEdge(edgeId: string, agentId: string = 'default') {
    const response = await apiClient.delete(`/api/graph/edges/${edgeId}`, { params: { agent_id: agentId } });
    return response.data;
  },

  async getNodeNeighbors(nodeId: string, params?: { max_depth?: number; direction?: string; agent_id?: string }) {
    const response = await apiClient.get(`/api/graph/nodes/${nodeId}/neighbors`, { params });
    return response.data;
  },

  async traverseBFS(data: { start_id: string; max_depth?: number; node_type_filter?: string; agent_id?: string }) {
    const response = await apiClient.post('/api/graph/traverse/bfs', data);
    return response.data;
  },

  async traverseDFS(data: { start_id: string; max_depth?: number; node_type_filter?: string; agent_id?: string }) {
    const response = await apiClient.post('/api/graph/traverse/dfs', data);
    return response.data;
  },

  async getShortestPath(params: { start_id: string; end_id: string; max_length?: number; agent_id?: string }) {
    const response = await apiClient.get('/api/graph/paths/shortest', { params });
    return response.data;
  },

  async graphSemanticSearch(data: { query: string; node_type?: string; limit?: number; agent_id?: string }) {
    const response = await apiClient.post('/api/graph/semantic/search', data);
    return response.data;
  },

  async graphHybridSearch(data: { query: string; node_type?: string; properties_filter?: Record<string, unknown>; limit?: number; agent_id?: string }) {
    const response = await apiClient.post('/api/graph/semantic/hybrid', data);
    return response.data;
  },

  async getGraphStats(agentId: string = 'default') {
    const response = await apiClient.get('/api/graph/stats', { params: { agent_id: agentId } });
    return response.data;
  },

  async getGraphHealth(agentId: string = 'default') {
    const response = await apiClient.get('/api/graph/health', { params: { agent_id: agentId } });
    return response.data;
  },

  async getImportantNodes(params?: { limit?: number; agent_id?: string }) {
    const response = await apiClient.get('/api/graph/algorithm/important-nodes', { params });
    return response.data;
  },

  async pageRank(params?: { damping?: number; max_iterations?: number; agent_id?: string }) {
    const response = await apiClient.get('/api/graph/algorithm/pagerank', { params });
    return response.data;
  },

  async detectCommunities(params?: { method?: string; agent_id?: string }) {
    const response = await apiClient.get('/api/graph/algorithm/communities', { params });
    return response.data;
  },

  async exportGraph(format: string = 'json', agentId: string = 'default') {
    const response = await apiClient.get(`/api/graph/export/${format}`, { params: { agent_id: agentId } });
    return response.data;
  },
};
