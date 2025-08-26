#!/usr/bin/env python3
import sys
import subprocess
import json
import math
from collections import defaultdict

def run_kubectl(args, input=None):
    if input is not None:
        p = subprocess.run(['kubectl'] + args, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    else:
        p = subprocess.run(['kubectl'] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise Exception(f"kubectl {' '.join(args)} failed: {p.stderr.decode()}")
    return p.stdout.decode()

def parse_quantity(qty):
    """
    兼容 cpu, memory, 以及扩展资源
    """
    if qty is None:
        return 0
    qty = str(qty)
    # cpu
    if qty.endswith('m'):
        return float(qty[:-1]) / 1000
    # memory
    mem_sfx = {'Ki': 2**10, 'Mi': 2**20, 'Gi': 2**30, 'Ti': 2**40, 'Pi': 2**50, 'Ei': 2**60}
    for sfx, mul in mem_sfx.items():
        if qty.endswith(sfx):
            return float(qty[:-len(sfx)]) * mul
    # cpu (cores)
    try:
        v = float(qty)
        return v
    except ValueError:
        pass
    # fallback, treat as 0
    return 0

def humanize(key, val):
    """
    输出更友好，支持常见资源名
    """
    if key == "cpu":
        if val < 1:
            return f"{val*1000:.0f}m"
        else:
            return f"{val:.2f}"
    elif key == "memory" or key.startswith("hugepages"):
        for unit, size in (("Ei",2**60), ("Pi",2**50), ("Ti",2**40), ("Gi",2**30), ("Mi",2**20), ("Ki",2**10)):
            if val >= size:
                return f"{val/size:.2f}{unit}"
        return f"{val:.0f}"
    else:
        # 其他资源直接输出
        return str(val)

def sum_resource_requests(cont_list):
    """
    返回 {resource: sum}
    """
    totals = defaultdict(float)
    for c in cont_list:
        req = c.get('resources', {}).get('requests', {})
        for k,v in req.items():
            totals[k] += parse_quantity(v)
    return totals

def get_pod_resource(pod):
    # 支持 initContainers
    totals = defaultdict(float)
    for section in ['containers', 'initContainers']:
        for c in pod['spec'].get(section, []):
            req = c.get('resources', {}).get('requests', {})
            for k, v in req.items():
                totals[k] += parse_quantity(v)
    return totals

def get_pods_on_node(allpods, nodename):
    return [p for p in allpods if p['spec'].get('nodeName', None) == nodename]

def get_node_remain(node, pods_on_node):
    from collections import defaultdict

    alloc = node['status']['allocatable']
    total = {k: parse_quantity(v) for k, v in alloc.items()}
    used = defaultdict(float)
    for pod in pods_on_node:
        pod_req = get_pod_resource(pod)
        for k, v in pod_req.items():
            used[k] += v

    remain = {}
    # 先正常计算
    for k, v in total.items():
        remain[k] = v - used.get(k, 0)

    # 特殊处理 lvm-ssd/lvm-hdd
    ann = node['metadata'].get('annotations', {})
    # hdd
    hdd_key = 'bec.baidu.com/lvm-hdd'
    hdd_rem_key = 'k8s.baiduyun.com/edge2cloud-lvm-hdd-remainder-InGIB'
    if hdd_key in total and total[hdd_key] > 0:
        hdd_rem = ann.get(hdd_rem_key)
        if hdd_rem is not None:
            try:
                remain[hdd_key] = float(hdd_rem)
            except Exception:
                remain[hdd_key] = 0
    # ssd
    ssd_key = 'bec.baidu.com/lvm-ssd'
    ssd_rem_key = 'k8s.baiduyun.com/edge2cloud-lvm-ssd-remainder-InGIB'
    if ssd_key in total and total[ssd_key] > 0:
        ssd_rem = ann.get(ssd_rem_key)
        if ssd_rem is not None:
            try:
                remain[ssd_key] = float(ssd_rem)
            except Exception:
                remain[ssd_key] = 0

    return total, used, remain

def check_taints_tolerations(node, pod):
    taints = node['spec'].get('taints', [])
    tolerations = pod['spec'].get('tolerations', [])
    blocking = []
    for t in taints:
        key = t.get('key')
        value = t.get('value', '')
        effect = t.get('effect')
        tolerated = False
        for tol in tolerations:
            tkey = tol.get('key', '')
            toper = tol.get('operator', 'Equal')
            tval = tol.get('value', '')
            teff = tol.get('effect', '')
            if toper == 'Exists':
                if tkey == key and (teff == '' or teff == effect):
                    tolerated = True
                    break
            else:
                # Equal
                if tkey == key and tval == value and (teff == '' or teff == effect):
                    tolerated = True
                    break
        if not tolerated:
            blocking.append(f"{key}={value}:{effect}")
    return blocking

def match_node_selector(node_labels, selector_terms):
    # selector_terms: list of nodeSelectorTerm
    for term in selector_terms:
        expressions = term.get('matchExpressions', [])
        ok = True
        for expr in expressions:
            key = expr['key']
            op = expr['operator']
            values = expr.get('values', [])
            v = node_labels.get(key)
            if op == "In":
                if v not in values:
                    ok = False
                    break
            elif op == "NotIn":
                if v in values:
                    ok = False
                    break
            elif op == "Exists":
                if key not in node_labels:
                    ok = False
                    break
            elif op == "DoesNotExist":
                if key in node_labels:
                    ok = False
                    break
            elif op == "Gt":
                try:
                    if int(v) <= int(values[0]):
                        ok = False
                        break
                except Exception:
                    ok = False
                    break
            elif op == "Lt":
                try:
                    if int(v) >= int(values[0]):
                        ok = False
                        break
                except Exception:
                    ok = False
                    break
        if ok:
            return True
    return False

def get_pvc_node(namespace, pod):
    # 只取第一个PVC
    for v in pod['spec'].get('volumes', []):
        if 'persistentVolumeClaim' in v:
            claim = v['persistentVolumeClaim']['claimName']
            pv = run_kubectl(['-n', namespace, 'get', 'pvc', claim, '-o', 'jsonpath={.spec.volumeName}']).strip()
            if not pv:
                continue
            pvjson = json.loads(run_kubectl(['get', 'pv', pv, '-o', 'json']))
            try:
                node = pvjson['spec']['nodeAffinity']['required']['nodeSelectorTerms'][0]['matchExpressions'][0]['values'][0]
                return node
            except Exception:
                return None
    return None

def main():
    if len(sys.argv) < 3:
        print("用法: check_scheduler.py <namespace> <pod> [node1 node2 ... | pvc]", file=sys.stderr)
        sys.exit(1)
    namespace, podname, *rest = sys.argv[1:]
    try:
        pod = json.loads(run_kubectl(['-n', namespace, 'get', 'pod', podname, '-o', 'json']))
    except Exception as e:
        print(e, file=sys.stderr)
        sys.exit(1)

    if not rest:
        nodesjson = json.loads(run_kubectl(['get', 'nodes', '-o', 'json']))
        node_names = [n['metadata']['name'] for n in nodesjson['items']]
    elif rest[0] == 'pvc':
        pvcnode = get_pvc_node(namespace, pod)
        if not pvcnode:
            print("无法从PVC定位节点", file=sys.stderr)
            sys.exit(1)
        node_names = [pvcnode]
        nodesjson = json.loads(run_kubectl(['get', 'node', pvcnode, '-o', 'json']))
        nodesjson = {'items': [nodesjson]}
    else:
        node_names = rest
        nodesjson = json.loads(run_kubectl(['get', 'nodes'] + node_names + ['-o', 'json']))

    allpods = json.loads(run_kubectl(['get', 'pods', '--all-namespaces', '-o', 'json']))['items']

    pod_req = get_pod_resource(pod)
    print("=== Scheduling Analysis ===")
    print("Pod requests:")
    for k in sorted(pod_req.keys()):
        print(f"  {k}: {humanize(k, pod_req[k])}")
    tolerations = pod['spec'].get('tolerations', [])
    print(f"Pod tolerations: {len(tolerations)}")
    for tol in tolerations:
        print(f"  - key: {tol.get('key','*')}, operator: {tol.get('operator','Equal')}, value: {tol.get('value','')}, effect: {tol.get('effect','*')}")
    affinity = pod['spec'].get('affinity', {})
    node_affinity = affinity.get('nodeAffinity', {})
    required = node_affinity.get('requiredDuringSchedulingIgnoredDuringExecution', {})
    terms = required.get('nodeSelectorTerms', []) if required else []
    print(f"Pod nodeSelector: {terms}")
    print()
    for node in nodesjson['items']:
        name = node['metadata']['name']
        unschedulable = node['spec'].get('unschedulable', False)
        if unschedulable:
            print(f"✗ {name}: UNSCHEDULABLE (cordoned)")
            continue
        name = node['metadata']['name']
        labels = node['metadata'].get('labels', {})
        if terms:
            if not match_node_selector(labels, terms):
                needed = []
                for term in terms:
                    for expr in term.get('matchExpressions', []):
                        if expr['operator'] == 'In':
                            needed.append(f"{expr['key']}={','.join(expr['values'])}")
                needed_str = '; '.join(needed)
                print(f"✗ {name}: 不满足 nodeAffinity，缺少标签: {needed_str}")
                continue
        blocking = check_taints_tolerations(node, pod)
        if blocking:
            print(f"✗ {name}: BLOCKED by taints")
            for b in blocking:
                print(f"    - Taint not tolerated: {b}")
            continue
        pods_on_node = get_pods_on_node(allpods, name)
        total, used, remain = get_node_remain(node, pods_on_node)
        schedulable = True
        for k in pod_req:
            req = pod_req[k]
            have = remain.get(k, 0)
            if req > have:
                print(f"✗ {name}: insufficient {k}: needs {humanize(k, req)}, available {humanize(k, have)}")
                schedulable = False
        if schedulable:
            print(f"✓ {name}: SCHEDULABLE")
            print("    Available resources:")
            for k in sorted(remain.keys()):
                print(f"      {k}: {humanize(k, remain[k])}")

if __name__ == "__main__":
    main()