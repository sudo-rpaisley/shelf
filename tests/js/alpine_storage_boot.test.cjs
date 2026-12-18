// Isolated actual inventory-code tests, not browser/privacy-setting evidence.
// Full real Alpine boot + native Browse is covered by unchanged strict E2E.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/vendor/alpinejs-csp-3.15.9.min.js', 'utf8');
const begin = source.indexOf('var an=new WeakMap,un=new Set;');
const end = source.indexOf('var w=class{', begin);
assert.ok(begin > 0 && end > begin, 'real native inventory anchors must exist');
const inventory = source.slice(begin, end);

function harness(denied = [], error = new DOMException('modeled refusal', 'SecurityError'), other = false) {
    class Storage {}
    const local = new Storage(), session = new Storage();
    const blocked = new Set(denied), reads = [];
    const getters = {};
    const state = {instances: {localStorage: local, sessionStorage: session}, blocked, error, reads, getters, other};
    const context = vm.createContext({Storage, DOMException, inventoryState: state});
    // Define accessors INSIDE the VM, just like browser add_init_script does.
    // Node's contextifying proxy can turn a throwing host-defined accessor
    // into undefined on an in-VM global read, which is not this fault model.
    vm.runInContext(`for(const name of ['localStorage','sessionStorage']){
        const get=()=>{
            inventoryState.reads.push(name);
            if(inventoryState.blocked.has(name))throw inventoryState.error;
            return inventoryState.instances[name];
        };
        inventoryState.getters[name]=get;
        Object.defineProperty(globalThis,name,{get});
    }
    if(inventoryState.other)Object.defineProperty(globalThis,'unrelatedPreference',{
        get(){throw inventoryState.error;}
    });`, context);
    // A formerly-global value hidden behind a native Storage getter must stay
    // denied if a component passes it through an alias, including after access
    // returns. No global getter/storage object is replaced by the implementation.
    const run = () => vm.runInContext(inventory, context);
    const has = value => { context.candidate = value; return vm.runInContext('un.has(candidate)', context); };
    return {context, local, session, getters, blocked, reads, run, has, error};
}

const test = process.argv[2];
if (['readable', 'local-denied', 'session-denied', 'both-denied'].includes(test)) {
    const denied = test === 'readable' ? [] : test === 'local-denied' ? ['localStorage'] :
        test === 'session-denied' ? ['sessionStorage'] : ['localStorage', 'sessionStorage'];
    const h = harness(denied);
    h.run();
    assert.equal(h.has(h.local), true);
    assert.equal(h.has(h.session), true);
    assert.equal(vm.runInContext('un.has(globalThis)', h.context), true);
    assert.equal(vm.runInContext('un.has(Object)', h.context), true);
    assert.equal(vm.runInContext('un.has(Set)', h.context), true);
    assert.equal(h.has({ordinaryComponentData: true}), false);
    assert.equal(h.has(null), false);
    for (const name of ['localStorage', 'sessionStorage']) {
        assert.equal(Object.getOwnPropertyDescriptor(h.context, name).get, h.getters[name]);
        if (denied.includes(name)) assert.throws(() => h.context[name], error => error === h.error);
    }
    h.blocked.clear();
    assert.equal(h.context.localStorage, h.local);
    assert.equal(h.context.sessionStorage, h.session);
    assert.equal(h.has(h.local), true, 'Storage alias remains sandbox-denied after access returns');
    assert.equal(h.has(h.session), true);
} else if (test === 'storage-other-errors') {
    for (const error of [new Error('application failure'),
        Object.assign(new Error('not a native storage refusal'), {name: 'SecurityError'}),
        new DOMException('wrong refusal class', 'QuotaExceededError'), null]) {
        const h = harness(['localStorage'], error);
        assert.throws(h.run, value => value === error, 'do not hide non-native/non-SecurityError failures');
    }
} else if (test === 'unrelated-security-error') {
    const h = harness([], new DOMException('not storage', 'SecurityError'), true);
    assert.throws(h.run, value => value === h.error, 'no global error suppression');
} else { throw Error('Unknown case ' + test); }
console.log(test + ': actual inventory boundary passed (isolated unit)');
