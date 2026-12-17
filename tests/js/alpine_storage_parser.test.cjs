// Defensive checks on the actual vendored parser. No Function/eval payload is
// executed, no browser CSP is changed, and no global Storage shim is installed.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');
const source = fs.readFileSync('static/vendor/alpinejs-csp-3.15.9.min.js', 'utf8');
const first = source.indexOf('var an=new WeakMap,un=new Set;');
const last = source.indexOf('function cn(', first);
assert.ok(first > 0 && last > first, 'actual inventory/parser boundary anchors must exist');

function parser(denied, storage = 'function') {
    const context = vm.createContext({DOMException, HTMLIFrameElement: class {}, HTMLScriptElement: class {}});
    vm.runInContext(`
        ${storage === 'function' ? 'globalThis.Storage=class Storage{};' : storage === 'missing' ? '' : 'globalThis.Storage={};'}
        globalThis.storageSample=${storage === 'function' ? 'new Storage()' : '({})'};
        globalThis.refusal=new DOMException('Synthetic model refusal','SecurityError');
        globalThis.storageGetters={};
        for(const name of ['localStorage','sessionStorage']){
            const get=()=>{${denied ? 'throw refusal;' : 'return storageSample;'}};
            storageGetters[name]=get;
            Object.defineProperty(globalThis,name,{get});
        }
    `, context);
    return {context, run: () => vm.runInContext(source.slice(first, last), context)};
}

for (const denied of [false, true]) {
    test((denied ? 'denied' : 'readable') + ': actual parser keeps data usable and global/value/member barriers intact', () => {
        const {context, run} = parser(denied); run();
        vm.runInContext(`
            globalThis.component={count:1,label:'ordinary component data'};
            globalThis.testScope={component,globalAlias:globalThis,objectAlias:Object,functionAlias:Function,
                evalAlias:eval,storageAlias:storageSample};
        `, context);
        assert.equal(vm.runInContext(`Re('component.count + 1')({scope:testScope})`, context), 2);
        for (const expression of ['globalAlias', 'objectAlias', 'functionAlias', 'evalAlias', 'storageAlias']) {
            context.expression = expression;
            assert.throws(() => vm.runInContext('Re(expression)({scope:testScope})', context), /global variables is prohibited/);
        }
        for (const property of ['constructor', 'prototype', '__proto__', '__defineGetter__', '__defineSetter__', 'insertAdjacentHTML']) {
            context.expression = 'component.' + property;
            assert.throws(() => vm.runInContext('Re(expression)({scope:testScope})', context), /prohibited/);
        }
        assert.equal(vm.runInContext(`['localStorage','sessionStorage'].every(name=>
            Object.getOwnPropertyDescriptor(globalThis,name).get===storageGetters[name])`, context), true);
    });
}

for (const storage of ['missing', 'not-function']) {
    test(storage + ' Storage: native getter refusal is rethrown, never continued without alias protection', () => {
        const {context, run} = parser(true, storage);
        assert.throws(run, error => error === context.refusal && error instanceof DOMException && error.name === 'SecurityError');
    });
}
